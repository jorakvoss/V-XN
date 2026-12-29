"""VEX 3.2 Phase 2 tests — Authenticated Narrow Voice Ingress Listener & TLS Verification."""

from __future__ import annotations

import json
import os
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from vex3.engine import VexConsoleEngine  # noqa: E402
from vex3.ha_reader import HomeAssistantReader  # noqa: E402
from vex3.state_bus import StateBus  # noqa: E402
from vex3.vocalizer import RestrictedVocalizer, VocalizerConfig  # noqa: E402
from vex3.voice_ingress import (  # noqa: E402
    VoiceIngressConfig,
    VoiceIngressServer,
    load_voice_ingress_config,
    validate_voice_ingress_config,
)


def _generate_self_signed_cert(tmp_dir: Path) -> tuple[Path, Path]:
    cert_path = tmp_dir / "vex-voice.crt"
    key_path = tmp_dir / "vex-voice.key"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-keyout",
            str(key_path),
            "-out",
            str(cert_path),
            "-days",
            "1",
            "-nodes",
            "-subj",
            "/CN=127.0.0.1",
            "-addext",
            "subjectAltName=IP:127.0.0.1,DNS:localhost",
        ],
        check=True,
        capture_output=True,
    )
    return cert_path, key_path


def _http_call(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    ssl_ctx: ssl.SSLContext | None = None,
    timeout: float = 4.0,
) -> tuple[int, dict]:
    req = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ssl_ctx) as resp:
            return int(resp.status), json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        try:
            raw = err.read().decode("utf-8", errors="replace")
        finally:
            err.close()
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = {"raw": raw}
        return int(err.code), parsed


class TestVex32Phase2VoiceIngress(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.bus = StateBus(self.tmp_path / "run_vex")
        self.token = "vex32_dedicated_voice_token_9876543210"
        self.cert_path, self.key_path = _generate_self_signed_cert(self.tmp_path)
        self.client_ssl = ssl.create_default_context(cafile=str(self.cert_path))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_disabled_by_default_strict_validation_and_credential_isolation(self) -> None:
        # Missing config file -> disabled by default, zero sockets bound
        missing_cfg, err = load_voice_ingress_config(self.tmp_path / "does_not_exist.json")
        self.assertFalse(missing_cfg.enabled)
        self.assertIsNotNone(err)

        srv_default = VoiceIngressServer(
            lambda q, **kw: (200, {"status": "OK"}),
            config_path=self.tmp_path / "does_not_exist.json",
        )
        self.assertFalse(srv_default.start())
        self.assertEqual(srv_default.get_status()["state"], "DISABLED")
        self.assertIsNone(srv_default.bound_port)

        # Wildcard / empty allowed_ips MUST be rejected
        for bad_ips in ((), ("*",), ("0.0.0.0/0",), ("::/0",), ("not-an-ip",)):
            ok, _ = validate_voice_ingress_config(
                VoiceIngressConfig(
                    enabled=True,
                    bind_host="127.0.0.1",
                    port=0,
                    allowed_ips=bad_ips,
                    tls_enabled=False,
                )
            )
            self.assertFalse(ok, f"Should reject allowed_ips={bad_ips!r}")

        # Dedicated credential isolation: VEX_COMMAND_TOKEN / VEX_VOCALIZER_SECRET must NEVER enable voice ingress
        with mock.patch.dict(
            os.environ,
            {
                "VEX_COMMAND_TOKEN": "console_command_token_1234567890",
                "VEX_VOCALIZER_SECRET": "vocalizer_webhook_secret_1234567890",
                "VEX_VOICE_TOKEN": "",
            },
            clear=False,
        ):
            srv_no_tok = VoiceIngressServer(
                lambda q, **kw: (200, {"status": "OK"}),
                config=VoiceIngressConfig(
                    enabled=True,
                    bind_host="127.0.0.1",
                    port=0,
                    allowed_ips=("127.0.0.1",),
                    token_file=str(self.tmp_path / "missing_voice_token"),
                    tls_enabled=False,
                ),
            )
            self.assertFalse(srv_no_tok.enabled)
            self.assertFalse(srv_no_tok.start())
            self.assertEqual(srv_no_tok.get_status()["state"], "CONFIG_ERROR")

        # VEX_ENABLE_VOICE_INGRESS=false kill-switch overrides enabled config file
        cfg_file = self.tmp_path / "voice_ingress.json"
        cfg_file.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "bind_host": "127.0.0.1",
                    "port": 0,
                    "allowed_ips": ["127.0.0.1"],
                    "tls_enabled": False,
                }
            ),
            encoding="utf-8",
        )
        with mock.patch.dict(os.environ, {"VEX_ENABLE_VOICE_INGRESS": "false"}):
            kill_cfg, _ = load_voice_ingress_config(cfg_file)
            self.assertFalse(kill_cfg.enabled)

        # Placeholder deploy template has enabled=false, tls_enabled=true, and zero real secrets/IPs
        tpl = json.loads(
            (REPO_ROOT / "vex3" / "deploy" / "voice_ingress.example.json").read_text(encoding="utf-8")
        )
        self.assertFalse(tpl["enabled"])
        self.assertTrue(tpl["tls_enabled"])
        self.assertIn("ufw", tpl["_comment"].lower())

    def test_tls_verified_https_end_to_end_and_zero_plaintext_downgrade(self) -> None:
        engine = VexConsoleEngine(
            initial_mode="live",
            state_bus=self.bus,
            ha_reader=HomeAssistantReader(enabled=False),
            vocalizer=RestrictedVocalizer(config=VocalizerConfig(enabled=False)),
        )
        cfg = VoiceIngressConfig(
            enabled=True,
            bind_host="127.0.0.1",
            port=0,
            allowed_ips=("127.0.0.1",),
            tls_enabled=True,
            tls_cert_file=str(self.cert_path),
            tls_key_file=str(self.key_path),
        )
        srv = VoiceIngressServer(
            engine.handle_voice_ask,
            policy_state_provider=engine.get_voice_policy_state,
            config=cfg,
            token=self.token,
        )
        try:
            self.assertTrue(srv.start())
            port = srv.bound_port
            self.assertIsNotNone(port)
            st = srv.get_status()
            self.assertEqual(st["state"], "LISTENING")
            self.assertTrue(st["tls"])
            # Status summary must NEVER leak token, file paths, or allowed IPs
            st_json = json.dumps(st)
            self.assertNotIn(self.token, st_json)
            self.assertNotIn(str(self.cert_path), st_json)
            self.assertNotIn("127.0.0.1", st_json)

            # 1. Verified HTTPS GET /api/voice/health
            h_code, h_body = _http_call(
                f"https://127.0.0.1:{port}/api/voice/health",
                headers={"Authorization": f"Bearer {self.token}"},
                ssl_ctx=self.client_ssl,
            )
            self.assertEqual(h_code, 200)
            self.assertEqual(h_body["status"], "ok")
            self.assertTrue(h_body["tls"])
            self.assertEqual(h_body["policy_state"], "READY")

            # 2. Verified HTTPS POST /api/voice/ask returns minimal contract (no telemetry/HA dump)
            ask_body = json.dumps(
                {"question": "What is your CPU load?", "request_id": "tls_req_01", "device_label": "Echo Dot"}
            ).encode("utf-8")
            a_code, a_body = _http_call(
                f"https://127.0.0.1:{port}/api/voice/ask",
                method="POST",
                headers={
                    "Authorization": f"Bearer {self.token}",
                    "Content-Type": "application/json",
                },
                body=ask_body,
                ssl_ctx=self.client_ssl,
            )
            self.assertEqual(a_code, 200)
            self.assertEqual(a_body["status"], "OK")
            self.assertFalse(a_body["suppress_speech"])
            self.assertTrue(a_body["spoken_text"])
            self.assertTrue(a_body["turn_id"].startswith("conv:"))
            # Zero raw system telemetry, HA summary, config, or token leaked
            for forbidden_key in ("system", "home_assistant", "events", "snapshot", "vocalizer", "token"):
                self.assertNotIn(forbidden_key, a_body)

            # 3. Untrusted client (default CA store, no custom cafile) MUST fail certificate verification
            strict_untrusted = ssl.create_default_context()
            with self.assertRaises(urllib.error.URLError):
                _http_call(
                    f"https://127.0.0.1:{port}/api/voice/health",
                    headers={"Authorization": f"Bearer {self.token}"},
                    ssl_ctx=strict_untrusted,
                )
        finally:
            srv.shutdown()
            engine.shutdown()

        # 4. Broken/corrupted TLS cert MUST fail closed (TLS_ERROR) — NEVER downgrade to plaintext HTTP!
        bad_cert = self.tmp_path / "corrupt.crt"
        bad_key = self.tmp_path / "corrupt.key"
        bad_cert.write_text("NOT A PEM CERTIFICATE", encoding="utf-8")
        bad_key.write_text("NOT A PEM KEY", encoding="utf-8")
        srv_bad_tls = VoiceIngressServer(
            lambda q, **kw: (200, {"status": "OK"}),
            config=VoiceIngressConfig(
                enabled=True,
                bind_host="127.0.0.1",
                port=0,
                allowed_ips=("127.0.0.1",),
                tls_enabled=True,
                tls_cert_file=str(bad_cert),
                tls_key_file=str(bad_key),
            ),
            token=self.token,
        )
        self.assertFalse(srv_bad_tls.start())
        self.assertEqual(srv_bad_tls.get_status()["state"], "TLS_ERROR")
        self.assertFalse(srv_bad_tls.get_status()["listening"])
        self.assertIsNone(srv_bad_tls.bound_port)

    def test_ip_allowlist_token_auth_browser_block_surface_and_auth_throttling(self) -> None:
        # 1. Source IP allowlist blocks non-allowlisted client (127.0.0.1 not in 198.51.100.10/32)
        srv_ip = VoiceIngressServer(
            lambda q, **kw: (200, {"status": "OK"}),
            config=VoiceIngressConfig(
                enabled=True,
                bind_host="127.0.0.1",
                port=0,
                allowed_ips=("198.51.100.10",),
                tls_enabled=False,
            ),
            token=self.token,
        )
        try:
            self.assertTrue(srv_ip.start())
            code, body = _http_call(
                f"http://127.0.0.1:{srv_ip.bound_port}/api/voice/health",
                headers={"Authorization": f"Bearer {self.token}"},
            )
            self.assertEqual(code, 403)
            self.assertEqual(body["status"], "FORBIDDEN")
        finally:
            srv_ip.shutdown()

        # 2. Allowlisted client: test auth, browser-origin block, minimal surface, and auth throttling
        srv = VoiceIngressServer(
            lambda q, **kw: (200, {"status": "OK"}),
            config=VoiceIngressConfig(
                enabled=True,
                bind_host="127.0.0.1",
                port=0,
                allowed_ips=("127.0.0.1",),
                tls_enabled=False,
                auth_fail_limit_per_min=2,
            ),
            token=self.token,
        )
        try:
            self.assertTrue(srv.start())
            base = f"http://127.0.0.1:{srv.bound_port}"

            # Minimal surface: console HUD / telemetry / command / mode routes DO NOT EXIST (404)
            for method, path in (
                ("GET", "/"),
                ("GET", "/api/telemetry"),
                ("POST", "/api/command"),
                ("POST", "/api/mode"),
                ("GET", "/api/vocalizer/status"),
            ):
                c, b = _http_call(
                    f"{base}{path}",
                    method=method,
                    headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"},
                    body=b"{}" if method == "POST" else None,
                )
                self.assertEqual(c, 404, f"Expected 404 on {method} {path}, got {c}")
                self.assertEqual(b["status"], "NOT_FOUND")

            # Browser Origin / Sec-Fetch-Site blocked even with valid token
            c_orig, _ = _http_call(
                f"{base}/api/voice/health",
                headers={"Authorization": f"Bearer {self.token}", "Origin": "https://evil.example"},
            )
            self.assertEqual(c_orig, 403)

            # Wrong/missing tokens -> 401 twice, then 429 auth-failure throttle
            c_u1, _ = _http_call(f"{base}/api/voice/health")
            c_u2, _ = _http_call(f"{base}/api/voice/health", headers={"Authorization": "Bearer wrong_token_000000"})
            c_rl, b_rl = _http_call(f"{base}/api/voice/health", headers={"Authorization": "Bearer wrong_token_000000"})
            self.assertEqual(c_u1, 401)
            self.assertEqual(c_u2, 401)
            self.assertEqual(c_rl, 429)
            self.assertEqual(b_rl["status"], "RATE_LIMITED")
        finally:
            srv.shutdown()

    def test_strict_request_validation_body_cap_replay_and_rate_limit(self) -> None:
        engine = VexConsoleEngine(
            initial_mode="live",
            state_bus=self.bus,
            ha_reader=HomeAssistantReader(enabled=False),
            vocalizer=RestrictedVocalizer(config=VocalizerConfig(enabled=False)),
            max_voice_per_minute=2,
        )
        srv = VoiceIngressServer(
            engine.handle_voice_ask,
            config=VoiceIngressConfig(
                enabled=True,
                bind_host="127.0.0.1",
                port=0,
                allowed_ips=("127.0.0.1",),
                tls_enabled=False,
                max_body_bytes=512,
            ),
            token=self.token,
        )
        try:
            self.assertTrue(srv.start())
            url = f"http://127.0.0.1:{srv.bound_port}/api/voice/ask"
            auth_hdr = {"X-Vex-Voice-Token": self.token, "Content-Type": "application/json"}

            # 415 Unsupported Media Type
            c_ct, _ = _http_call(
                url, method="POST", headers={"X-Vex-Voice-Token": self.token, "Content-Type": "text/plain"}, body=b"hi"
            )
            self.assertEqual(c_ct, 415)

            # 413 Payload Too Large
            c_big, _ = _http_call(
                url, method="POST", headers=auth_hdr, body=json.dumps({"question": "x" * 600}).encode("utf-8")
            )
            self.assertEqual(c_big, 413)

            # 400 Unknown field (parameter smuggling blocked)
            c_unk, _ = _http_call(
                url,
                method="POST",
                headers=auth_hdr,
                body=json.dumps({"question": "hello", "action": "toggle_bolt"}).encode("utf-8"),
            )
            self.assertEqual(c_unk, 400)

            # 400 Invalid request_id
            c_rid, _ = _http_call(
                url,
                method="POST",
                headers=auth_hdr,
                body=json.dumps({"question": "hello", "request_id": "bad id; drop"}).encode("utf-8"),
            )
            self.assertEqual(c_rid, 400)

            # 200 Valid ask + replay suppression on same request_id
            p1 = json.dumps({"question": "Check CPU", "request_id": "replay_01"}).encode("utf-8")
            c1, b1 = _http_call(url, method="POST", headers=auth_hdr, body=p1)
            self.assertEqual((c1, b1["status"]), (200, "OK"))

            c_dup, b_dup = _http_call(url, method="POST", headers=auth_hdr, body=p1)
            self.assertEqual((c_dup, b_dup["status"]), (200, "DUPLICATE_SUPPRESSED"))
            self.assertTrue(b_dup["suppress_speech"])
            self.assertEqual(b_dup["spoken_text"], "")

            # 2nd unique ask -> OK; 3rd unique ask -> 429 RATE_LIMITED
            p2 = json.dumps({"question": "Check RAM", "request_id": "replay_02"}).encode("utf-8")
            p3 = json.dumps({"question": "Check storage", "request_id": "replay_03"}).encode("utf-8")
            c2, b2 = _http_call(url, method="POST", headers=auth_hdr, body=p2)
            c3, b3 = _http_call(url, method="POST", headers=auth_hdr, body=p3)
            self.assertEqual((c2, b2["status"]), (200, "OK"))
            self.assertEqual((c3, b3["status"]), (429, "RATE_LIMITED"))
            self.assertTrue(b3["suppress_speech"])
            self.assertEqual(b3["spoken_text"], "")
        finally:
            srv.shutdown()
            engine.shutdown()

    def test_bounded_concurrency_socket_timeout_and_clean_shutdown(self) -> None:
        entered = threading.Event()
        release = threading.Event()

        def slow_handler(question: str, **kwargs):
            entered.set()
            release.wait(timeout=3.0)
            return 200, {
                "status": "OK",
                "turn_id": "conv:test:1",
                "spoken_text": "All clear.",
                "suppress_speech": False,
                "speech_reason": "VOICE_PIPELINE_HANDLES_TTS",
            }

        srv = VoiceIngressServer(
            slow_handler,
            config=VoiceIngressConfig(
                enabled=True,
                bind_host="127.0.0.1",
                port=0,
                allowed_ips=("127.0.0.1",),
                tls_enabled=False,
                max_concurrent=1,
                socket_timeout_seconds=1.0,
            ),
            token=self.token,
        )
        try:
            self.assertTrue(srv.start())
            url = f"http://127.0.0.1:{srv.bound_port}/api/voice/ask"
            hdrs = {"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"}
            payload = json.dumps({"question": "Status?"}).encode("utf-8")

            first_result: list[tuple[int, dict]] = []

            def run_first() -> None:
                first_result.append(_http_call(url, method="POST", headers=hdrs, body=payload))

            t1 = threading.Thread(target=run_first, daemon=True)
            t1.start()
            self.assertTrue(entered.wait(timeout=2.0))

            # 2nd concurrent request immediately hits bounded concurrency -> 503 BUSY
            c_busy, b_busy = _http_call(url, method="POST", headers=hdrs, body=payload)
            self.assertEqual(c_busy, 503)
            self.assertEqual(b_busy["status"], "BUSY")
            self.assertTrue(b_busy["suppress_speech"])
            self.assertEqual(b_busy["spoken_text"], "")

            release.set()
            t1.join(timeout=2.0)
            self.assertEqual(first_result[0][0], 200)

            # Verify stalled client socket times out cleanly without hanging the server
            raw_sock = socket.create_connection(("127.0.0.1", srv.bound_port), timeout=2.0)
            try:
                raw_sock.sendall(
                    (
                        "POST /api/voice/ask HTTP/1.1\r\n"
                        "Host: 127.0.0.1\r\n"
                        f"Authorization: Bearer {self.token}\r\n"
                        "Content-Type: application/json\r\n"
                        "Content-Length: 50\r\n\r\n"
                        '{"question":'
                    ).encode("utf-8")
                )
                raw_sock.settimeout(2.5)
                resp_data = raw_sock.recv(1024)
                self.assertIn(b"408", resp_data)
            finally:
                raw_sock.close()
        finally:
            srv.shutdown()

        self.assertEqual(srv.get_status()["state"], "STOPPED")
        self.assertFalse(srv.get_status()["listening"])

    def test_https_sim_isolation_and_zero_vocalizer_webhook_double_speak(self) -> None:
        webhook_calls: list[str] = []

        def spy_sender(url: str, headers: dict, body: bytes, timeout_s: float) -> tuple[int, str]:
            webhook_calls.append(url)
            return 200, ""

        voc = RestrictedVocalizer(
            config=VocalizerConfig(
                enabled=True,
                transport="ha_webhook",
                ha_url="http://127.0.0.1:8123",
                webhook_id="vex32_p2_webhook_0123456789",
            ),
            http_sender=spy_sender,
        )
        engine = VexConsoleEngine(
            initial_mode="live",
            state_bus=self.bus,
            ha_reader=HomeAssistantReader(enabled=False),
            vocalizer=voc,
        )
        srv = VoiceIngressServer(
            engine.handle_voice_ask,
            policy_state_provider=engine.get_voice_policy_state,
            config=VoiceIngressConfig(
                enabled=True,
                bind_host="127.0.0.1",
                port=0,
                allowed_ips=("127.0.0.1",),
                tls_enabled=True,
                tls_cert_file=str(self.cert_path),
                tls_key_file=str(self.key_path),
            ),
            token=self.token,
        )
        try:
            self.assertTrue(srv.start())
            url = f"https://127.0.0.1:{srv.bound_port}/api/voice/ask"
            hdrs = {"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"}

            # 1. Live mode -> single spoken_text returned, ZERO vocalizer webhook calls
            c1, b1 = _http_call(
                url,
                method="POST",
                headers=hdrs,
                body=json.dumps({"question": "Check CPU load", "request_id": "https_live_1"}).encode("utf-8"),
                ssl_ctx=self.client_ssl,
            )
            self.assertEqual((c1, b1["status"]), (200, "OK"))
            self.assertFalse(b1["suppress_speech"])
            self.assertTrue(b1["spoken_text"])
            time.sleep(0.05)
            self.assertEqual(webhook_calls, [])

            # 2. Switch console to SIM mode -> honest console reply, suppressed speech, zero live bus writes
            engine.set_telemetry_mode("simulated")
            c2, b2 = _http_call(
                url,
                method="POST",
                headers=hdrs,
                body=json.dumps({"question": "Hello Vex", "request_id": "https_sim_1"}).encode("utf-8"),
                ssl_ctx=self.client_ssl,
            )
            self.assertEqual((c2, b2["status"]), (200, "SIMULATION_MUTED"))
            self.assertTrue(b2["suppress_speech"])
            self.assertEqual(b2["spoken_text"], "")
            self.assertEqual(b2["faceplate_status"], "SIMULATED")
            self.assertEqual(list(self.bus.commands_dir.glob("*.json")), [])
            self.assertEqual(webhook_calls, [])
        finally:
            srv.shutdown()
            engine.shutdown()


if __name__ == "__main__":
    unittest.main()
