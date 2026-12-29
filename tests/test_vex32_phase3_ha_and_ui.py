"""VEX 3.2 Phase 3 tests — HA vex_conversation Integration, TLS Handshake Limits & Console UI."""

from __future__ import annotations

import ast
import importlib.util
import json
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
VEX3_DIR = REPO_ROOT / "vex3"
HA_COMP_DIR = VEX3_DIR / "deploy" / "ha_custom_component" / "vex_conversation"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from vex3.engine import VexConsoleEngine  # noqa: E402
from vex3.ha_reader import HomeAssistantReader  # noqa: E402
from vex3.state_bus import StateBus  # noqa: E402
from vex3.vocalizer import RestrictedVocalizer, VocalizerConfig  # noqa: E402
from vex3.voice_ingress import VoiceIngressConfig, VoiceIngressServer  # noqa: E402


def _load_vex_conv_client_module():
    """Import vex_conversation.const and vex_conversation.client without requiring HA core."""
    pkg_name = "vex_conversation_testpkg"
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
    return mod_const, mod_client


def _generate_cert(tmp_dir: Path) -> tuple[Path, Path]:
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


class TestVex32Phase3HAAndUI(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.bus = StateBus(self.tmp_path / "run_vex")
        self.token = "vex32_phase3_dedicated_voice_token_12345"
        self.cert_path, self.key_path = _generate_cert(self.tmp_path)
        self.const_mod, self.client_mod = _load_vex_conv_client_module()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_vex_client_enforces_https_verified_ca_no_redirects_and_no_retry_timeout(self) -> None:
        VexVoiceClient = self.client_mod.VexVoiceClient
        VexClientConfigError = self.client_mod.VexClientConfigError
        VexConnectionError = self.client_mod.VexConnectionError
        VexRedirectBlockedError = self.client_mod.VexRedirectBlockedError
        VexTimeoutError = self.client_mod.VexTimeoutError

        # 1. Strictly rejects HTTP, embedded creds, query strings, short tokens, missing CA file
        for bad_url in (
            "http://127.0.0.1:5001",
            "https://user:pass@127.0.0.1:5001",
            "https://127.0.0.1:5001?foo=bar",
            "https://127.0.0.1:5001/extra",
            "",
        ):
            with self.assertRaises(VexClientConfigError, msg=f"Should reject {bad_url!r}"):
                VexVoiceClient(base_url=bad_url, voice_token=self.token)

        with self.assertRaises(VexClientConfigError):
            VexVoiceClient(base_url="https://127.0.0.1:5001", voice_token="short")

        with self.assertRaises(VexClientConfigError):
            VexVoiceClient(
                base_url="https://127.0.0.1:5001",
                voice_token=self.token,
                ca_cert_path=str(self.tmp_path / "missing.crt"),
            )

        # 2. Verified HTTPS against real VoiceIngressServer using locally issued CA/cert
        engine = VexConsoleEngine(
            initial_mode="live",
            state_bus=self.bus,
            ha_reader=HomeAssistantReader(enabled=False),
            vocalizer=RestrictedVocalizer(config=VocalizerConfig(enabled=False)),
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
            base_url = f"https://127.0.0.1:{srv.bound_port}"

            # Untrusted client without ca_cert_path MUST fail certificate verification
            untrusted_client = VexVoiceClient(base_url=base_url, voice_token=self.token)
            with self.assertRaises(VexConnectionError):
                untrusted_client.check_health()

            # Trusted client with ca_cert_path succeeds cleanly
            client = VexVoiceClient(
                base_url=base_url,
                voice_token=self.token,
                ca_cert_path=str(self.cert_path),
            )
            health = client.check_health()
            self.assertEqual(health["status"], "ok")
            reply = client.ask("What is your CPU load?", device_label="Echo Dot", language="en")
            self.assertEqual(reply.status, "OK")
            self.assertFalse(reply.suppress_speech)
            self.assertTrue(reply.spoken_text)
        finally:
            srv.shutdown()
            engine.shutdown()

        # 3. Redirect blocking (302/307 NEVER followed, credentials NEVER forwarded) & no-retry timeout
        call_count = [0]
        mode = ["redirect"]
        target_received_auth = [False]

        class _RedirectOrTimeoutHandler(BaseHTTPRequestHandler):
            def log_message(self, format, *args) -> None:
                pass

            def do_POST(self) -> None:
                call_count[0] += 1
                if self.path == "/stolen":
                    if self.headers.get("Authorization"):
                        target_received_auth[0] = True
                    self.send_response(200)
                    self.end_headers()
                    return
                if mode[0] == "redirect":
                    self.send_response(307)
                    self.send_header("Location", f"https://127.0.0.1:{self.server.server_address[1]}/stolen")
                    self.end_headers()
                    return
                # Slow timeout mode (client disconnects on timeout -> BrokenPipeError expected)
                time.sleep(1.5)
                try:
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'{"status":"OK","spoken_text":"late","suppress_speech":false}')
                except OSError:
                    pass

        ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ssl_ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ssl_ctx.load_cert_chain(certfile=str(self.cert_path), keyfile=str(self.key_path))
        aux_srv = HTTPServer(("127.0.0.1", 0), _RedirectOrTimeoutHandler)
        aux_srv.socket = ssl_ctx.wrap_socket(aux_srv.socket, server_side=True)
        aux_port = aux_srv.server_address[1]
        aux_thread = threading.Thread(target=aux_srv.serve_forever, daemon=True)
        aux_thread.start()

        try:
            client = VexVoiceClient(
                base_url=f"https://127.0.0.1:{aux_port}",
                voice_token=self.token,
                ca_cert_path=str(self.cert_path),
                timeout_seconds=1.0,
            )
            with self.assertRaises(VexRedirectBlockedError):
                client.ask("Check CPU")
            self.assertFalse(target_received_auth[0], "Bearer token must NEVER be forwarded on redirect")

            # Timeout test: must raise VexTimeoutError and NEVER retry!
            mode[0] = "timeout"
            call_count[0] = 0
            with self.assertRaises(VexTimeoutError):
                client.ask("Check RAM")
            self.assertEqual(call_count[0], 1, "Ambiguous voice timeout must NEVER be retried")
        finally:
            aux_srv.shutdown()
            aux_srv.server_close()

    def test_tls_handshake_stalled_connections_bounded_and_non_blocking(self) -> None:
        VexVoiceClient = self.client_mod.VexVoiceClient
        srv = VoiceIngressServer(
            lambda q, **kw: (
                200,
                {
                    "status": "OK",
                    "turn_id": "conv:t:1",
                    "spoken_text": "All nominal.",
                    "suppress_speech": False,
                    "speech_reason": "VOICE_PIPELINE_HANDLES_TTS",
                },
            ),
            config=VoiceIngressConfig(
                enabled=True,
                bind_host="127.0.0.1",
                port=0,
                allowed_ips=("127.0.0.1",),
                tls_enabled=True,
                tls_cert_file=str(self.cert_path),
                tls_key_file=str(self.key_path),
                max_concurrent=1,
                socket_timeout_seconds=1.0,
            ),
            token=self.token,
        )
        stalled_sockets: list[socket.socket] = []
        try:
            self.assertTrue(srv.start())
            port = srv.bound_port

            # 1. Open a stalled raw TCP client that NEVER sends TLS ClientHello
            s_stall = socket.create_connection(("127.0.0.1", port), timeout=2.0)
            stalled_sockets.append(s_stall)
            time.sleep(0.05)

            # 2. Verified HTTPS client MUST STILL succeed immediately (accept loop is NOT blocked!)
            client = VexVoiceClient(
                base_url=f"https://127.0.0.1:{port}",
                voice_token=self.token,
                ca_cert_path=str(self.cert_path),
                timeout_seconds=2.0,
            )
            t0 = time.monotonic()
            health = client.check_health()
            self.assertEqual(health["status"], "ok")
            self.assertLess(time.monotonic() - t0, 0.8, "Stalled TLS handshake blocked accept loop!")

            # 3. Flood stalled sockets beyond max_connections (max_concurrent + 2 = 3):
            #    excess sockets are rejected immediately without spawning unbounded threads
            for _ in range(5):
                stalled_sockets.append(socket.create_connection(("127.0.0.1", port), timeout=2.0))
            time.sleep(0.15)
            self.assertGreaterEqual(srv.get_status()["requests_rejected"], 1)

            # 4. After socket_timeout_seconds (~1.0s), stalled handshakes time out and free slots
            time.sleep(1.15)
            health_after = client.check_health()
            self.assertEqual(health_after["status"], "ok")
        finally:
            for s in stalled_sockets:
                try:
                    s.close()
                except OSError:
                    pass
            srv.shutdown()

    def test_ha_integration_contracts_suppressed_speech_zero_control_and_redaction(self) -> None:
        # 1. Manifest & translations validation
        manifest = json.loads((HA_COMP_DIR / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["domain"], "vex_conversation")
        self.assertTrue(manifest["config_flow"])
        self.assertIn("conversation", manifest["dependencies"])

        strings = json.loads((HA_COMP_DIR / "strings.json").read_text(encoding="utf-8"))
        en_trans = json.loads((HA_COMP_DIR / "translations" / "en.json").read_text(encoding="utf-8"))
        self.assertEqual(strings, en_trans)
        self.assertIn("ca_cert_path", strings["config"]["step"]["user"]["data"])
        self.assertIn("redirect_blocked", strings["config"]["error"])

        # 2. Static security audit across every file in vex_conversation/
        for py_file in HA_COMP_DIR.glob("*.py"):
            src = py_file.read_text(encoding="utf-8")
            ast.parse(src)  # Must parse cleanly
            self.assertNotIn("CERT_NONE", src, f"{py_file.name} must never disable TLS cert verification")
            self.assertNotIn("verify_ssl=False", src, f"{py_file.name} must never disable TLS verification")
            self.assertNotIn("ssl=False", src, f"{py_file.name} must never disable TLS")
            self.assertNotIn("services.async_call", src, f"{py_file.name} must never invoke HA device services")
            self.assertNotIn("async_converse", src, f"{py_file.name} must never fall back to general HA agent")

        # 3. Verify ConversationEntity feature flags (zero CONTROL) & suppressed-speech IntentResponse contract
        conv_src = (HA_COMP_DIR / "conversation.py").read_text(encoding="utf-8")
        self.assertIn("_attr_supported_features = ConversationEntityFeature(0)", conv_src)

        diag_src = (HA_COMP_DIR / "diagnostics.py").read_text(encoding="utf-8")
        self.assertIn("async_redact_data", diag_src)
        self.assertIn("REDACTED_FIELDS", diag_src)
        self.assertIn("voice_token", self.const_mod.REDACTED_FIELDS)

        # Simulate Home Assistant's IntentResponse + Assist pipeline tts_input extraction
        class _MockIntentResponse:
            def __init__(self, language: str) -> None:
                self.language = language
                self.speech: dict = {}
                self.error_code = None

            def async_set_speech(self, speech: str) -> None:
                self.speech["plain"] = {"speech": speech, "extra_data": None}

            def async_set_error(self, code, message: str) -> None:
                self.error_code = code
                self.async_set_speech(message)

        VexVoiceReply = self.client_mod.VexVoiceReply

        # Build helper logic matching conversation.py's build_intent_response
        # Load conversation.py safely by stubbing minimal homeassistant modules
        ha_stubs = {}
        for mod_name in (
            "homeassistant",
            "homeassistant.components",
            "homeassistant.components.conversation",
            "homeassistant.config_entries",
            "homeassistant.const",
            "homeassistant.core",
            "homeassistant.helpers",
            "homeassistant.helpers.intent",
            "homeassistant.helpers.entity_platform",
        ):
            ha_stubs[mod_name] = types.ModuleType(mod_name)

        class _FakeConvEntity:
            pass

        ha_stubs["homeassistant.components.conversation"].ConversationEntity = _FakeConvEntity
        ha_stubs["homeassistant.components.conversation"].ConversationEntityFeature = int
        ha_stubs["homeassistant.components.conversation"].ConversationInput = object
        ha_stubs["homeassistant.components.conversation"].ConversationResult = object
        ha_stubs["homeassistant.config_entries"].ConfigEntry = object
        ha_stubs["homeassistant.const"].MATCH_ALL = "*"
        ha_stubs["homeassistant.core"].HomeAssistant = object
        ha_stubs["homeassistant.helpers.intent"].IntentResponse = _MockIntentResponse
        ha_stubs["homeassistant.helpers"].intent = ha_stubs["homeassistant.helpers.intent"]
        ha_stubs["homeassistant.helpers.entity_platform"].AddEntitiesCallback = object

        saved = {k: sys.modules.get(k) for k in ha_stubs}
        sys.modules.update(ha_stubs)
        try:
            spec_conv = importlib.util.spec_from_file_location(
                "vex_conversation_testpkg.conversation", HA_COMP_DIR / "conversation.py"
            )
            mod_conv = importlib.util.module_from_spec(spec_conv)
            spec_conv.loader.exec_module(mod_conv)

            # Normal daytime reply -> plain speech populated for single Assist TTS playback
            r_day = VexVoiceReply(
                status="OK",
                spoken_text="Core temperature is 48 degrees Celsius.",
                suppress_speech=False,
                speech_reason="VOICE_PIPELINE_HANDLES_TTS",
            )
            ir_day = mod_conv.build_intent_response(r_day, language="en")
            tts_day = ir_day.speech.get("plain", {}).get("speech", "")
            self.assertEqual(tts_day, "Core temperature is 48 degrees Celsius.")
            self.assertIsNone(ir_day.error_code)

            # Suppressed replies (overnight, simulation, echo, duplicate) -> empty speech, NO error fallback!
            for st, reason in (
                ("OVERNIGHT_SILENT", "OVERNIGHT_SILENT"),
                ("SIMULATION_MUTED", "SIMULATION_MUTED"),
                ("ECHO_SUPPRESSED", "ECHO_SUPPRESSED"),
                ("DUPLICATE_SUPPRESSED", "DUPLICATE_SUPPRESSED"),
            ):
                r_sup = VexVoiceReply(
                    status=st,
                    spoken_text="",
                    suppress_speech=True,
                    speech_reason=reason,
                )
                ir_sup = mod_conv.build_intent_response(r_sup, language="en")
                self.assertEqual(ir_sup.speech, {}, f"Expected empty speech dict for {st}")
                self.assertEqual(ir_sup.speech.get("plain", {}).get("speech", ""), "")
                self.assertIsNone(ir_sup.error_code, f"Suppressed reply {st} must not set HA error_code")
        finally:
            for k, old in saved.items():
                if old is None:
                    sys.modules.pop(k, None)
                else:
                    sys.modules[k] = old

    def test_frontend_phase3_voice_vs_typed_ui_contracts(self) -> None:
        html = (VEX3_DIR / "templates" / "index.html").read_text(encoding="utf-8")
        css = (VEX3_DIR / "static" / "css" / "style.css").read_text(encoding="utf-8")
        js = (VEX3_DIR / "static" / "js" / "console.js").read_text(encoding="utf-8")

        self.assertIn('id="conv-voice-pill"', html)
        self.assertIn(".conv-turn.conv-turn-voice", css)
        self.assertIn(".conv-src-voice", css)
        self.assertIn(".conv-src-typed", css)
        self.assertIn("renderVoiceIngressStatus", js)
        self.assertIn("VOICE: TLS", js)
        self.assertIn("VOICE: NIGHT", js)
        self.assertIn("VOICE: SIM", js)
        self.assertIn("VOICE PIPELINE", js)
        # Typed SPEAK toggle & low-CPU guards remain intact
        self.assertIn("btn-conv-speak", html)
        self.assertIn("SCOPE_FPS_MS", js)
        self.assertIn("visibilitychange", js)


if __name__ == "__main__":
    unittest.main()
