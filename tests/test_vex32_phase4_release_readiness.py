"""VEX 3.2 Phase 4 End-to-End Voice Lifecycle, Deployment & Extended Security Audit Tests."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
VEX2_DIR = REPO_ROOT / "vex2"
DEPLOY_DIR = REPO_ROOT / "vex3" / "deploy"
HA_COMP_DIR = DEPLOY_DIR / "ha_custom_component" / "vex_conversation"
for _p in (str(REPO_ROOT), str(VEX2_DIR), str(REPO_ROOT / "tests")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import vex2 as vex_core  # noqa: E402
from test_vex31_phase5_release_readiness import audit_repository_security  # noqa: E402
from vex3.engine import VexConsoleEngine  # noqa: E402
from vex3.ha_reader import HomeAssistantReader  # noqa: E402
from vex3.state_bus import StateBus  # noqa: E402
from vex3.vocalizer import RestrictedVocalizer, VocalizerConfig  # noqa: E402
from vex3.voice_ingress import VoiceIngressConfig, VoiceIngressServer  # noqa: E402


def _load_vex_client():
    pkg_name = "vex_conv_e2e_pkg"
    pkg = types.ModuleType(pkg_name)
    pkg.__path__ = [str(HA_COMP_DIR)]
    sys.modules[pkg_name] = pkg

    spec_const = importlib.util.spec_from_file_location(f"{pkg_name}.const", HA_COMP_DIR / "const.py")
    mod_const = importlib.util.module_from_spec(spec_const)
    sys.modules[f"{pkg_name}.const"] = mod_const
    spec_const.loader.exec_module(mod_const)

    spec_client = importlib.util.spec_from_file_location(f"{pkg_name}.client", HA_COMP_DIR / "client.py")
    mod_client = importlib.util.module_from_spec(spec_client)
    sys.modules[f"{pkg_name}.client"] = mod_client
    spec_client.loader.exec_module(mod_client)
    return mod_client.VexVoiceClient


def _generate_ca_and_leaf_cert(tmp_dir: Path) -> tuple[Path, Path, Path]:
    """Generate a local CA and signed leaf cert with SAN IP:127.0.0.1 + DNS:vex.home.arpa."""
    ca_key = tmp_dir / "vex-voice-ca.key"
    ca_crt = tmp_dir / "vex-voice-ca.crt"
    leaf_key = tmp_dir / "vex-voice.key"
    leaf_csr = tmp_dir / "vex-voice.csr"
    leaf_crt = tmp_dir / "vex-voice.crt"
    ext_file = tmp_dir / "ext.cnf"

    subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
            "-nodes", "-days", "1", "-keyout", str(ca_key), "-out", str(ca_crt),
            "-subj", "/CN=VEX Test CA",
            "-addext", "basicConstraints=critical,CA:TRUE,pathlen:0",
            "-addext", "keyUsage=critical,keyCertSign,cRLSign",
        ],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [
            "openssl", "req", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
            "-nodes", "-keyout", str(leaf_key), "-out", str(leaf_csr),
            "-subj", "/CN=vex.home.arpa",
        ],
        check=True,
        capture_output=True,
    )
    ext_file.write_text(
        "basicConstraints=CA:FALSE\n"
        "keyUsage=digitalSignature,keyEncipherment\n"
        "extendedKeyUsage=serverAuth\n"
        "subjectAltName=DNS:vex.home.arpa,IP:127.0.0.1\n",
        encoding="utf-8",
    )
    subprocess.run(
        [
            "openssl", "x509", "-req", "-in", str(leaf_csr),
            "-CA", str(ca_crt), "-CAkey", str(ca_key), "-CAcreateserial",
            "-out", str(leaf_crt), "-days", "1", "-sha256",
            "-extfile", str(ext_file),
        ],
        check=True,
        capture_output=True,
    )
    return ca_crt, leaf_crt, leaf_key


class TestVex32Phase4ReleaseReadiness(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_day = os.environ.get("VEX_FORCE_DAY")
        self._orig_night = os.environ.get("VEX_FORCE_NIGHT")
        os.environ["VEX_FORCE_DAY"] = "1"
        os.environ.pop("VEX_FORCE_NIGHT", None)
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.bus = StateBus(self.tmp_path / "run_vex")
        self.ca_crt, self.leaf_crt, self.leaf_key = _generate_ca_and_leaf_cert(self.tmp_path)
        self.token = "vex32_e2e_dedicated_voice_token_98765"
        self.VexVoiceClient = _load_vex_client()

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

    def test_end_to_end_vex32_full_voice_console_tls_and_restart_lifecycle(self) -> None:
        webhook_calls: list[dict] = []

        def spy_webhook(url: str, headers: dict, body: bytes, timeout_s: float) -> tuple[int, str]:
            webhook_calls.append(json.loads(body.decode("utf-8")))
            return 200, ""

        vex = vex_core.Vex(state_bus=self.bus, auto_detect_touch=False)
        vex.nap_started = 1.0
        vex.nap_end = 120.0
        vex.publish_state(2.0, overnight=False, standby=False, force=True)

        stop_core = threading.Event()
        standby_flag = threading.Event()

        def _core_loop() -> None:
            t = 3.0
            while not stop_core.is_set():
                stby = standby_flag.is_set()
                vex.process_commands(t, standby=stby)
                vex.publish_state(t, overnight=stby, standby=stby)
                t += 0.125
                time.sleep(0.02)

        core_thread = threading.Thread(target=_core_loop, daemon=True)
        core_thread.start()

        ha_reader = HomeAssistantReader(
            enabled=True, status_file=self.ha_status, memory_file=self.ha_mem
        )
        voc = RestrictedVocalizer(
            config=VocalizerConfig(
                enabled=True,
                transport="ha_webhook",
                ha_url="http://127.0.0.1:8123",
                webhook_id="vex32_p4_e2e_webhook_012345",
                min_interval_seconds=1.0,
                dedupe_window_seconds=2.0,
            ),
            secret="e2e-webhook-secret",
            http_sender=spy_webhook,
        )
        engine = VexConsoleEngine(
            initial_mode="live",
            state_bus=self.bus,
            ha_reader=ha_reader,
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
                tls_cert_file=str(self.leaf_crt),
                tls_key_file=str(self.leaf_key),
            ),
            token=self.token,
        )
        engine.voice_ingress = srv

        try:
            self.assertTrue(srv.start())
            # Verified HTTPS client trusting the local CA (not leaf directly — proves full CA chain trust!)
            client = self.VexVoiceClient(
                base_url=f"https://127.0.0.1:{srv.bound_port}",
                voice_token=self.token,
                ca_cert_path=str(self.ca_crt),
                timeout_seconds=3.0,
            )

            # 1. Daytime nap wake + spoken reply + SPI sync + ZERO outbound webhook double-speak
            r1 = client.ask("How is Pi-hole and the network?", request_id="e2e_v1", device_label="Echo Dot")
            self.assertEqual(r1.status, "OK")
            self.assertFalse(r1.suppress_speech)
            self.assertIn("Pi hole", r1.spoken_text)
            self.assertEqual(r1.faceplate_status, "EXECUTED")
            self.assertIsNone(vex.nap_started)
            self.assertEqual(vex.conv_turn_id, r1.turn_id)
            time.sleep(0.05)
            self.assertEqual(len(webhook_calls), 0)

            # 2. Legitimate follow-up immediately after -> succeeds (NOT falsely suppressed)
            r_follow = client.ask("What about RAM?", request_id="e2e_v2", device_label="Echo Dot")
            self.assertEqual(r_follow.status, "OK")
            self.assertFalse(r_follow.suppress_speech)
            self.assertTrue(r_follow.spoken_text)

            # 3. Acoustic echo of Vex's own multi-word reply -> ECHO_SUPPRESSED
            r_echo = client.ask(r1.spoken_text, request_id="e2e_v3", device_label="Echo Dot")
            self.assertEqual(r_echo.status, "ECHO_SUPPRESSED")
            self.assertTrue(r_echo.suppress_speech)
            self.assertEqual(r_echo.spoken_text, "")

            # 4. Typed console turn with SPEAK ON -> shares transcript & still invokes vocalizer webhook
            c_typed, resp_typed = engine.ask_conversation("How is storage?", speak=True, wait_for_ack_s=0.5)
            self.assertEqual(c_typed, 200)
            deadline = time.monotonic() + 1.5
            while time.monotonic() < deadline and len(webhook_calls) < 1:
                time.sleep(0.02)
            self.assertEqual(len(webhook_calls), 1)
            self.assertEqual(engine.get_snapshot()["conversation"]["turn_count"], 3)

            # 5. Overnight standby -> strict silence, dark faceplate, recorded in console, never queued
            standby_flag.set()
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                if engine.get_snapshot()["sleep"]["state"] == "OVERNIGHT_STANDBY":
                    break
                time.sleep(0.03)
            r_night = client.ask("Check CPU load", request_id="e2e_v4", device_label="Echo Dot")
            self.assertEqual(r_night.status, "OVERNIGHT_SILENT")
            self.assertTrue(r_night.suppress_speech)
            self.assertEqual(r_night.spoken_text, "")
            self.assertEqual(r_night.faceplate_status, "DEFERRED_OVERNIGHT")
            standby_flag.clear()
            time.sleep(0.1)
            self.assertEqual(len(webhook_calls), 1)

            # 6. Simulation mode -> honest console reply, suppressed speech, zero live bus writes
            engine.set_telemetry_mode("simulated")
            prev_turn = vex.conv_turn_id
            r_sim = client.ask("Hello Vex", request_id="e2e_v5", device_label="Echo Dot")
            self.assertEqual(r_sim.status, "SIMULATION_MUTED")
            self.assertTrue(r_sim.suppress_speech)
            self.assertEqual(r_sim.spoken_text, "")
            self.assertEqual(r_sim.faceplate_status, "SIMULATED")
            self.assertEqual(vex.conv_turn_id, prev_turn)
            self.assertEqual(len(webhook_calls), 1)

            # 7. Service restart persistence -> stop & restart voice ingress cleanly
            engine.set_telemetry_mode("live")
            srv.shutdown()
            self.assertEqual(srv.get_status()["state"], "STOPPED")
            self.assertTrue(srv.start())
            client2 = self.VexVoiceClient(
                base_url=f"https://127.0.0.1:{srv.bound_port}",
                voice_token=self.token,
                ca_cert_path=str(self.ca_crt),
                timeout_seconds=3.0,
            )
            self.assertEqual(client2.check_health()["status"], "ok")

            # Verify Vex Core 8 FPS draw loop remains fast alongside active TLS voice ingress
            vex.draw(50.0)
            t0 = time.monotonic()
            for i in range(20):
                frame = vex.draw(50.2 + i * vex_core.FRAME_DELAY)
                self.assertEqual(frame.size, (480, 320))
            avg_ms = ((time.monotonic() - t0) / 20) * 1000.0
            self.assertLess(avg_ms, 80.0)
        finally:
            stop_core.set()
            core_thread.join(timeout=2.0)
            engine.shutdown()

    def test_vex32_deploy_templates_gitignore_and_readme_readiness(self) -> None:
        gitignore = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
        for pat in ("voice_ingress.json", "*voice_token*", "*.crt", "*.key", "*.pem", "*.csr"):
            self.assertIn(pat, gitignore, f".gitignore missing pattern: {pat}")

        core_svc = (DEPLOY_DIR / "vex-core.service").read_text(encoding="utf-8")
        console_svc = (DEPLOY_DIR / "vex-console.service").read_text(encoding="utf-8")
        self.assertIn("V-XN-3.2", core_svc)
        self.assertIn("V-XN-3.2", console_svc)
        self.assertIn('Environment="VEX_HOST=127.0.0.1"', console_svc)
        self.assertIn("VEX_VOICE_INGRESS_CONFIG", console_svc)

        tpl = (DEPLOY_DIR / "voice_ingress.example.json").read_text(encoding="utf-8")
        self.assertIn("vex.home.arpa", tpl)
        self.assertIn("OpenSSH", tpl)

        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        for topic in (
            "V-XN-3.2",
            "V-XN-3.1",
            "vex.home.arpa",
            "subjectAltName=DNS:vex.home.arpa",
            "vex-voice-ca.crt",
            "TLS Certificate Renewal",
            "ufw allow OpenSSH",
            "vex_conversation",
            "Compatibility Requirements",
            "Real-Hardware Acceptance Test Checklist",
            "Roll Back from VEX 3.2 to Production VEX 3.1",
            "Phase 6B",
        ):
            self.assertIn(topic, readme, f"README missing required VEX 3.2 topic: {topic}")

    def test_vex32_extended_security_and_tls_artifact_audit(self) -> None:
        # 1. Live repo must pass extended audit (including zero certs/keys/voice_ingress.json/tokens)
        violations = audit_repository_security(
            REPO_ROOT,
            skip_files={
                REPO_ROOT / "tests" / "test_vex31_phase5_release_readiness.py",
                Path(__file__),
            },
        )
        self.assertEqual(violations, [], "\n".join(violations))

        # 2. Verify force-staged TLS private key or voice_ingress.json inside .venv is STILL caught!
        fake_repo = self.tmp_path / "fake_tls_audit"
        fake_repo.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "-C", str(fake_repo), "init", "-q"], check=True)
        venv_dir = fake_repo / "vex3" / ".venv"
        venv_dir.mkdir(parents=True, exist_ok=True)
        (venv_dir / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
        (venv_dir / "vex-voice.key").write_text(
            "-----BEGIN " + "PRIVATE KEY-----\nFAKE\n-----END " + "PRIVATE KEY-----\n",
            encoding="utf-8",
        )
        (venv_dir / "voice_ingress.json").write_text('{"enabled": true}\n', encoding="utf-8")
        subprocess.run(
            ["git", "-C", str(fake_repo), "add", "-f", "vex3/.venv/vex-voice.key", "vex3/.venv/voice_ingress.json"],
            check=True,
        )
        found = audit_repository_security(fake_repo)
        joined = "\n".join(found)
        self.assertIn("vex-voice.key", joined)
        self.assertIn("voice_ingress.json", joined)


if __name__ == "__main__":
    unittest.main()
