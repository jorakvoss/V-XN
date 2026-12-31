"""VEX 3.3 (Phase 6B — Phase 6) Deployment Templates, Session Review & Final Security Audit Tests."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEPLOY_DIR = REPO_ROOT / "vex3" / "deploy"
HA_COMP_DIR = DEPLOY_DIR / "ha_custom_component" / "vex_conversation"
for _p in (str(REPO_ROOT), str(REPO_ROOT / "tests")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from test_vex31_phase5_release_readiness import audit_repository_security  # noqa: E402
from vex3.conversation_memory import ConversationMemoryStore  # noqa: E402
from vex3.engine import VexConsoleEngine  # noqa: E402
from vex3.ha_reader import HomeAssistantReader  # noqa: E402
from vex3.llm_provider import DEFAULT_OLLAMA_ENDPOINT, DEFAULT_TIMEOUT_SECONDS, LLMProvider, LLMResult  # noqa: E402
from vex3.personality_profiles import (  # noqa: E402
    PROFILE_BOSS,
    PROFILE_UNKNOWN,
    ProfileAuthorizationError,
)
from vex3.state_bus import StateBus  # noqa: E402
from vex3.vocalizer import RestrictedVocalizer, VocalizerConfig  # noqa: E402


class _StubLLM(LLMProvider):
    name = "stub_ollama"

    @property
    def enabled(self) -> bool:
        return True

    def generate(self, prompt: str, *, system_prompt: str = "", request_id: str | None = None) -> LLMResult:
        return LLMResult(
            ok=True,
            text="Astromech systems are tuned and ready for exploration.",
            provider=self.name,
            model="qwen3:4b-instruct",
            status="OK",
            latency_ms=55,
        )

    def get_status(self) -> dict:
        return {
            "enabled": True,
            "provider": self.name,
            "model": "qwen3:4b-instruct",
            "state": "READY",
            "display_state": "READY",
            "requests_succeeded": 1,
            "fallbacks": 0,
            "last_latency_ms": 55,
        }


class TestVex33Phase6ReleaseReadiness(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_vex33_deployment_templates_metadata_and_readme_consistency(self) -> None:
        # 1. Literal loopback endpoint & untouched 3.2s production default
        self.assertEqual(DEFAULT_OLLAMA_ENDPOINT, "http://127.0.0.1:11435")
        self.assertEqual(DEFAULT_TIMEOUT_SECONDS, 3.2)

        # 2. Deployment templates target V-XN-3.3 side-by-side while preserving VEX 3.2 & localhost-only console
        core_svc = (DEPLOY_DIR / "vex-core.service").read_text(encoding="utf-8")
        console_svc = (DEPLOY_DIR / "vex-console.service").read_text(encoding="utf-8")
        self.assertIn("V-XN-3.3", core_svc)
        self.assertIn("V-XN-3.2", core_svc)
        self.assertIn("Never run more than one vex-core instance", core_svc)
        self.assertIn("V-XN-3.3", console_svc)
        self.assertIn("V-XN-3.2", console_svc)
        self.assertIn('Environment="VEX_HOST=127.0.0.1"', console_svc)
        self.assertIn("VEX_LLM_CONFIG", console_svc)
        self.assertIn("VEX_ENABLE_LLM", console_svc)
        self.assertIn("VEX_OWNER_TOKEN_FILE", console_svc)

        # 3. Placeholder-only example configs preserve disabled-by-default & production timeout defaults
        llm_ex = json.loads((DEPLOY_DIR / "llm.example.json").read_text(encoding="utf-8"))
        self.assertFalse(llm_ex["enabled"])
        self.assertEqual(llm_ex["endpoint"], "http://127.0.0.1:11435")
        self.assertEqual(llm_ex["model"], "qwen3:4b-instruct")
        self.assertIn("qwen3:1.7b", llm_ex["allowed_models"])
        self.assertEqual(llm_ex["timeout_seconds"], 3.2)
        self.assertIn("5.5", llm_ex["_timeout_coordination_note"])
        self.assertIn("7.5", llm_ex["_timeout_coordination_note"])

        vi_ex = json.loads((DEPLOY_DIR / "voice_ingress.example.json").read_text(encoding="utf-8"))
        self.assertFalse(vi_ex["enabled"])
        self.assertEqual(vi_ex["socket_timeout_seconds"], 5.0)
        self.assertIn("6.5", vi_ex["_timeout_coordination_note"])

        manifest = json.loads((HA_COMP_DIR / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["version"], "3.3.0")

        # 4. .gitignore blocks all private configs, tokens, SSH keys, TLS keys, and DBs
        gitignore = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
        for pat in (
            "llm.json",
            "owner_token",
            "voice_ingress.json",
            "vocalizer.json",
            "id_rsa",
            "id_ed25519",
            "*.crt",
            "*.key",
            "*.pem",
            "*.sqlite3",
        ):
            self.assertIn(pat, gitignore, f".gitignore missing required exclusion: {pat}")

        # 5. README covers all VEX 3.3 Phase 6 documentation & acceptance checklist sections
        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        for topic in (
            "V-XN-3.3",
            "V-XN-3.2",
            "vex-ollama-tunnel.service",
            "http://127.0.0.1:11435",
            "qwen3:4b-instruct",
            "qwen3:1.7b",
            "~/.config/vex/llm.json",
            "~/.config/vex/owner_token",
            "Multiple Tabs Sharing the Same Browser Profile",
            "REVERT",
            "5.5s",
            "6.5s",
            "7.5s",
            "Reconfigure",
            "Overall monotonic request deadline",
            "Transport per-socket I/O timeout",
            "### A. Service & Infrastructure Verification",
            "### B. Deterministic Telemetry Precedence",
            "### C. Local Conversational Inference",
            "### D. Personality Profiles & Authenticated Boss Mode Lease",
            "### E. Conversation Memory & Isolation",
            "### F. Physical Voice Lifecycle",
            "### G. Existing Policies Preserved",
            "### H. Resource Impact",
            "### I. Failure & Rollback Verification",
            "Roll Back from VEX 3.3 to Production VEX 3.2",
            "backup-vex32",
        ):
            self.assertIn(topic, readme, f"README.md missing required VEX 3.3 Phase 6 topic: {topic}")

    def test_session_cookie_isolation_and_restart_stale_cookie_rejection(self) -> None:
        now_box = [5000.0]
        bus = StateBus(self.tmp_path / "run_vex")
        engine = VexConsoleEngine(
            initial_mode="live",
            state_bus=bus,
            ha_reader=HomeAssistantReader(enabled=False),
            llm_provider=_StubLLM(),
            memory_store=ConversationMemoryStore(clock=lambda: now_box[0]),
            vocalizer=RestrictedVocalizer(config=VocalizerConfig(enabled=False)),
            clock=lambda: now_box[0],
        )
        try:
            # Primary browser profile authenticates temporary Boss lease
            boss_cookie, _ = engine.activate_boss_lease(
                authorized_owner=True, ttl_seconds=900.0, source="console_text"
            )
            engine.ask_conversation(
                "Explain starship ion drives.", speak=False, session_id=boss_cookie, wait_for_ack_s=0.0
            )

            # Separate browser profile / independent cookie jar sees UNKNOWN & zero Boss data
            incognito_cookie = "independent-cookie-jar-session-xyz"
            snap_incog = engine.get_snapshot(session_id=incognito_cookie)
            self.assertEqual(snap_incog["interaction_profile"]["active_profile"], PROFILE_UNKNOWN)
            self.assertFalse(snap_incog["interaction_profile"]["boss_active"])
            self.assertIsNone(snap_incog["interaction_profile"]["boss_expires_in_s"])
            self.assertEqual(snap_incog["conversation_memory"]["turns_used"], 0)
            self.assertEqual(snap_incog["conversation"]["recent_turns"], [])

            # Unauthorized cookie jar cannot revoke active Boss lease
            with self.assertRaises(ProfileAuthorizationError):
                engine.revoke_boss_lease(session_id=incognito_cookie, authorized_owner=False)

            # Authorized cookie jar sees Boss countdown, memory, and turn
            snap_boss = engine.get_snapshot(session_id=boss_cookie)
            self.assertEqual(snap_boss["interaction_profile"]["active_profile"], PROFILE_BOSS)
            self.assertTrue(snap_boss["interaction_profile"]["boss_active"])
            self.assertEqual(snap_boss["conversation_memory"]["turns_used"], 1)
            self.assertEqual(len(snap_boss["conversation"]["recent_turns"]), 1)
        finally:
            engine.shutdown()

        # After service restart, presenting the OLD boss_cookie MUST revert to UNKNOWN with empty memory
        restarted = VexConsoleEngine(
            initial_mode="live",
            state_bus=bus,
            ha_reader=HomeAssistantReader(enabled=False),
            llm_provider=_StubLLM(),
            vocalizer=RestrictedVocalizer(config=VocalizerConfig(enabled=False)),
        )
        try:
            snap_stale = restarted.get_snapshot(session_id=boss_cookie)
            self.assertEqual(snap_stale["interaction_profile"]["active_profile"], PROFILE_UNKNOWN)
            self.assertFalse(snap_stale["interaction_profile"]["boss_active"])
            self.assertIsNone(snap_stale["interaction_profile"]["boss_expires_in_s"])
            self.assertEqual(snap_stale["conversation_memory"]["turns_used"], 0)
        finally:
            restarted.shutdown()

    def test_vex33_full_security_and_ssh_owner_artifact_audit(self) -> None:
        # 1. Clean live repository audit (both tracked and untracked files)
        violations = audit_repository_security(
            REPO_ROOT,
            skip_files={
                REPO_ROOT / "tests" / "test_vex31_phase5_release_readiness.py",
                REPO_ROOT / "tests" / "test_vex32_phase4_release_readiness.py",
                Path(__file__),
            },
        )
        self.assertEqual(violations, [], "\n".join(violations))

        # 2. Verify SSH private keys, owner_token, and llm.json are caught even when staged inside .venv
        fake_repo = self.tmp_path / "fake_v33_audit"
        fake_repo.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "-C", str(fake_repo), "init", "-q"], check=True)
        venv_dir = fake_repo / "vex3" / ".venv"
        venv_dir.mkdir(parents=True, exist_ok=True)
        (venv_dir / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
        (venv_dir / "id_ed25519").write_text(
            "-----BEGIN " + "OPENSSH PRIVATE KEY-----\nFAKE\n-----END " + "OPENSSH PRIVATE KEY-----\n",
            encoding="utf-8",
        )
        (venv_dir / "owner_token").write_text("super-secret-owner-token\n", encoding="utf-8")
        (venv_dir / "llm.json").write_text('{"enabled": true}\n', encoding="utf-8")
        subprocess.run(
            [
                "git", "-C", str(fake_repo), "add", "-f",
                "vex3/.venv/id_ed25519", "vex3/.venv/owner_token", "vex3/.venv/llm.json",
            ],
            check=True,
        )
        found = audit_repository_security(fake_repo)
        joined = "\n".join(found)
        self.assertIn("id_ed25519", joined)
        self.assertIn("owner_token", joined)
        self.assertIn("llm.json", joined)


if __name__ == "__main__":
    unittest.main()
