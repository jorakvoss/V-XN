"""Phase 4 integration, security & frontend contract tests for VEX 3.1 Console UI."""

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

REPO_ROOT = Path(__file__).resolve().parent.parent
VEX2_DIR = REPO_ROOT / "vex2"
VEX3_DIR = REPO_ROOT / "vex3"
for _p in (str(REPO_ROOT), str(VEX2_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import vex2 as vex_core  # noqa: E402
from vex3.conversation import ConversationValidationError, MAX_TRANSCRIPT_TURNS  # noqa: E402
from vex3.engine import VexConsoleEngine  # noqa: E402
from vex3.ha_reader import HomeAssistantReader  # noqa: E402
from vex3.state_bus import StateBus, build_default_state  # noqa: E402
from vex3.vocalizer import RestrictedVocalizer, VocalizerConfig  # noqa: E402


def _make_webhook_config() -> VocalizerConfig:
    return VocalizerConfig(
        enabled=True,
        transport="ha_webhook",
        ha_url="http://127.0.0.1:8123",
        webhook_id="vex_test_webhook_0123456789",
        preannounce=False,
        timeout_seconds=1.0,
        min_interval_seconds=1.0,
        ambiguous_cooldown_seconds=5.0,
        dedupe_window_seconds=2.0,
        max_per_minute=20,
    )


def _wait_for_terminal_speech(engine: VexConsoleEngine, req_id: str, timeout_s: float = 2.0) -> dict:
    deadline = time.monotonic() + timeout_s
    last = {}
    while time.monotonic() < deadline:
        rec = engine.get_vocalizer_request(req_id)
        if rec is not None:
            last = rec
            if rec.get("status") not in ("QUEUED", "DISPATCHING"):
                return rec
        time.sleep(0.02)
    return last


class TestVex31Phase4ConsoleUI(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_force_day = os.environ.get("VEX_FORCE_DAY")
        os.environ["VEX_FORCE_DAY"] = "1"
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.bus = StateBus(self.tmp_path / "vex_bus")
        self.ha_disabled = HomeAssistantReader(enabled=False)

    def tearDown(self) -> None:
        if self._orig_force_day is None:
            os.environ.pop("VEX_FORCE_DAY", None)
        else:
            os.environ["VEX_FORCE_DAY"] = self._orig_force_day
        self.tmp.cleanup()

    def test_live_conversation_syncs_faceplate_and_honest_speech_acceptance(self) -> None:
        sent_calls: list[tuple[str, dict]] = []

        def fake_sender(url: str, headers: dict, body: bytes, timeout_s: float) -> tuple[int, str]:
            sent_calls.append((url, json.loads(body.decode("utf-8"))))
            return 200, ""

        vex = vex_core.Vex(state_bus=self.bus, auto_detect_touch=False)
        vex.publish_state(10.0, overnight=False, standby=False, force=True)

        stop = threading.Event()

        def core_tick() -> None:
            t = 11.0
            while not stop.is_set():
                vex.process_commands(t, standby=False)
                vex.publish_state(t, overnight=False, standby=False)
                t += 0.125
                time.sleep(0.02)

        worker = threading.Thread(target=core_tick, daemon=True)
        worker.start()

        voc = RestrictedVocalizer(
            config=_make_webhook_config(),
            secret="test-secret-xyz",
            http_sender=fake_sender,
        )
        engine = VexConsoleEngine(
            initial_mode="live",
            state_bus=self.bus,
            ha_reader=self.ha_disabled,
            vocalizer=voc,
        )
        try:
            initial_console_events = len(engine._live_console_events)
            code, resp = engine.ask_conversation("How are your temps?", speak=True, wait_for_ack_s=0.5)
            self.assertEqual(code, 200)

            turn = resp["turn"]
            self.assertTrue(turn["turn_id"].startswith("conv:"))
            self.assertEqual(resp["faceplate_ack"]["status"], "EXECUTED")
            self.assertTrue(resp["faceplate_ack"]["displayed"])
            self.assertEqual(resp["faceplate_ack"]["turn_id"], turn["turn_id"])
            self.assertEqual(vex.conv_turn_id, turn["turn_id"])

            # Speech worker finishes asynchronously and reports ACCEPTED_BY_HA (never playback_confirmed=True)
            req_id = resp["speech"]["request_id"]
            final_speech = _wait_for_terminal_speech(engine, req_id)
            self.assertEqual(final_speech["status"], "ACCEPTED_BY_HA")
            self.assertFalse(final_speech["playback_confirmed"])
            self.assertEqual(len(sent_calls), 1)
            self.assertIn("/api/webhook/vex_test_webhook_0123456789", sent_calls[0][0])

            # Subsequent snapshot reflects synchronized turn + updated speech status
            snap = engine.get_snapshot()
            self.assertEqual(snap["conversation"]["turn_count"], 1)
            snap_turn = snap["conversation"]["recent_turns"][-1]
            self.assertEqual(snap_turn["turn_id"], turn["turn_id"])
            self.assertEqual(snap_turn["speech"]["status"], "ACCEPTED_BY_HA")
            self.assertTrue(snap_turn["core_synced"])
            self.assertTrue(snap["vocalizer"]["default_speak_on"])

            # Conversation turns kept separate from BOTH console and merged system event log
            self.assertEqual(len(engine._live_console_events), initial_console_events)
            self.assertFalse(
                any(turn["display_text"] in e.get("message", "") for e in snap["events"]),
                "Conversational reply should stay separate from routine System Event Log",
            )
        finally:
            stop.set()
            worker.join(timeout=1.0)
            engine.shutdown()

    def test_text_reply_succeeds_when_core_offline_or_stale_and_vocalizer_disabled(self) -> None:
        voc = RestrictedVocalizer(config=VocalizerConfig(enabled=False))
        engine = VexConsoleEngine(
            initial_mode="live",
            state_bus=self.bus,
            ha_reader=self.ha_disabled,
            vocalizer=voc,
        )
        try:
            # 1. Core OFFLINE (no state.json)
            code, resp = engine.ask_conversation("Are you sleeping?", speak=True)
            self.assertEqual(code, 200)
            self.assertEqual(resp["faceplate_ack"]["status"], "CORE_OFFLINE")
            self.assertFalse(resp["faceplate_ack"]["displayed"])
            self.assertEqual(resp["speech"]["status"], "DISABLED")
            self.assertFalse(resp["vocalizer"]["default_speak_on"])
            self.assertIn("isn't reporting sleep", resp["turn"]["display_text"].lower())

            # 2. Core STALE (state.json timestamped 90s in the past)
            self.bus.ensure_dirs()
            stale_state = build_default_state()
            stale_state["updated_at"] = (datetime.now(timezone.utc) - timedelta(seconds=90)).isoformat()
            self.bus.state_file.write_text(json.dumps(stale_state), encoding="utf-8")
            old_ts = time.time() - 90
            os.utime(self.bus.state_file, (old_ts, old_ts))

            code2, resp2 = engine.ask_conversation("Are you awake?", speak=True)
            self.assertEqual(code2, 200)
            self.assertEqual(resp2["faceplate_ack"]["status"], "CORE_STALE")
            self.assertIn("stale", resp2["turn"]["display_text"].lower())

            code3, resp3 = engine.ask_conversation("Is the restraining bolt on?", speak=False)
            self.assertEqual(code3, 200)
            self.assertIn("stale", resp3["turn"]["display_text"].lower())
        finally:
            engine.shutdown()

    def test_overnight_standby_console_reply_silent_and_faceplate_dark(self) -> None:
        sent_calls: list[str] = []

        def fake_sender(url: str, headers: dict, body: bytes, timeout_s: float) -> tuple[int, str]:
            sent_calls.append(url)
            return 200, ""

        vex = vex_core.Vex(state_bus=self.bus, auto_detect_touch=False)
        vex.publish_state(10.0, overnight=True, standby=True, force=True)

        stop = threading.Event()

        def core_tick() -> None:
            t = 11.0
            while not stop.is_set():
                vex.process_commands(t, standby=True)
                vex.publish_state(t, overnight=True, standby=True)
                t += 0.125
                time.sleep(0.02)

        worker = threading.Thread(target=core_tick, daemon=True)
        worker.start()

        voc = RestrictedVocalizer(config=_make_webhook_config(), http_sender=fake_sender)
        engine = VexConsoleEngine(
            initial_mode="live",
            state_bus=self.bus,
            ha_reader=self.ha_disabled,
            vocalizer=voc,
        )
        try:
            code, resp = engine.ask_conversation("Still awake?", speak=True, wait_for_ack_s=0.5)
            self.assertEqual(code, 200)
            self.assertEqual(resp["faceplate_ack"]["status"], "DEFERRED_OVERNIGHT")
            self.assertFalse(resp["faceplate_ack"]["displayed"])
            self.assertEqual(resp["speech"]["status"], "SUPPRESSED_OVERNIGHT")
            self.assertEqual(resp["vocalizer"]["state"], "OVERNIGHT_MUTED")
            self.assertEqual(len(sent_calls), 0)
        finally:
            stop.set()
            worker.join(timeout=1.0)
            engine.shutdown()

    def test_vocalizer_timeout_ambiguous_no_retry_and_text_succeeds(self) -> None:
        call_count = 0

        def timeout_sender(url: str, headers: dict, body: bytes, timeout_s: float) -> tuple[int, str]:
            nonlocal call_count
            call_count += 1
            raise TimeoutError("simulated read timeout")

        voc = RestrictedVocalizer(config=_make_webhook_config(), http_sender=timeout_sender)
        engine = VexConsoleEngine(
            initial_mode="live",
            state_bus=self.bus,
            ha_reader=self.ha_disabled,
            vocalizer=voc,
        )
        try:
            code, resp = engine.ask_conversation("Check CPU", speak=True)
            self.assertEqual(code, 200)
            self.assertTrue(resp["turn"]["display_text"])
            req_id = resp["speech"]["request_id"]
            final_speech = _wait_for_terminal_speech(engine, req_id)
            self.assertEqual(final_speech["status"], "TIMEOUT_AMBIGUOUS")
            self.assertFalse(final_speech["playback_confirmed"])
            self.assertEqual(call_count, 1)
            self.assertEqual(engine.get_vocalizer_status()["state"], "TIMEOUT_AMBIGUOUS")
        finally:
            engine.shutdown()

    def test_sim_mode_conversation_isolated_from_live_bus_and_speech(self) -> None:
        sent_calls: list[str] = []

        def fake_sender(url: str, headers: dict, body: bytes, timeout_s: float) -> tuple[int, str]:
            sent_calls.append(url)
            return 200, ""

        voc = RestrictedVocalizer(config=_make_webhook_config(), http_sender=fake_sender)
        engine = VexConsoleEngine(
            initial_mode="simulated",
            state_bus=self.bus,
            ha_reader=self.ha_disabled,
            vocalizer=voc,
        )
        try:
            sim_events_before = len(engine._sim_events)
            code, resp = engine.ask_conversation("How are you?", speak=True)
            self.assertEqual(code, 200)
            self.assertEqual(resp["faceplate_ack"]["status"], "SIMULATED")
            self.assertEqual(resp["speech"]["status"], "SKIPPED_SIMULATION")
            self.assertEqual(resp["vocalizer"]["state"], "SIMULATED_MUTED")
            self.assertEqual(len(sent_calls), 0)
            # Zero live commands written to state bus
            self.assertEqual(list(self.bus.commands_dir.glob("*.json")), [])
            # Routine simulated system event log unchanged
            self.assertEqual(len(engine._sim_events), sim_events_before)
        finally:
            engine.shutdown()

    def test_validation_ram_bound_and_rate_limit(self) -> None:
        voc = RestrictedVocalizer(config=VocalizerConfig(enabled=False))
        engine = VexConsoleEngine(
            initial_mode="simulated",
            state_bus=self.bus,
            ha_reader=self.ha_disabled,
            vocalizer=voc,
            max_conv_per_minute=12,
        )
        try:
            with self.assertRaises(ConversationValidationError):
                engine.ask_conversation("   ")
            with self.assertRaises(ConversationValidationError):
                engine.ask_conversation("x" * 201)
            with self.assertRaises(ConversationValidationError):
                engine.ask_conversation("hello", source="untrusted_source")

            for i in range(12):
                code, _ = engine.ask_conversation(f"status check {i}", speak=False)
                self.assertEqual(code, 200)

            snap = engine.get_snapshot()
            self.assertEqual(len(snap["conversation"]["recent_turns"]), MAX_TRANSCRIPT_TURNS)

            # 13th request within 60s hits rate limit
            code_rl, resp_rl = engine.ask_conversation("one too many", speak=False)
            self.assertEqual(code_rl, 429)
            self.assertEqual(resp_rl["status"], "RATE_LIMITED")
        finally:
            engine.shutdown()

    def test_app_conversation_and_vocalizer_endpoints_protected_by_guard(self) -> None:
        src = (VEX3_DIR / "app.py").read_text(encoding="utf-8")
        tree = ast.parse(src)

        guarded_funcs: dict[str, bool] = {}
        route_map: dict[str, str] = {}

        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name in (
                "conversation_ask",
                "vocalizer_status",
                "vocalizer_request_status",
            ):
                calls_guard = any(
                    isinstance(sub, ast.Call)
                    and isinstance(sub.func, ast.Name)
                    and sub.func.id == "_guard_command"
                    for sub in ast.walk(node)
                )
                guarded_funcs[node.name] = calls_guard
                for dec in node.decorator_list:
                    if isinstance(dec, ast.Call) and dec.args and isinstance(dec.args[0], ast.Constant):
                        route_map[node.name] = str(dec.args[0].value)

        self.assertEqual(
            route_map,
            {
                "conversation_ask": "/api/conversation/ask",
                "vocalizer_status": "/api/vocalizer/status",
                "vocalizer_request_status": "/api/vocalizer/requests/<request_id>",
            },
        )
        for fn_name, has_guard in guarded_funcs.items():
            self.assertTrue(has_guard, f"Endpoint {fn_name} must call _guard_command()")

    def test_frontend_phase4_ui_contracts_and_honest_speech_labels(self) -> None:
        html = (VEX3_DIR / "templates" / "index.html").read_text(encoding="utf-8")
        css = (VEX3_DIR / "static" / "css" / "style.css").read_text(encoding="utf-8")
        js = (VEX3_DIR / "static" / "js" / "console.js").read_text(encoding="utf-8")

        for html_id in (
            "panel-conversation",
            "conv-vocalizer-pill",
            "conv-turn-count",
            "conv-history",
            "conv-progress",
            "conv-form",
            "conv-input",
            "btn-conv-speak",
            "btn-conv-send",
        ):
            self.assertIn(f'id="{html_id}"', html)

        for tab_name in ('data-tab="core"', 'data-tab="systems"', 'data-tab="chat"', 'data-tab="log"'):
            self.assertIn(tab_name, html)

        self.assertIn('data-active-tab="chat"', css)
        self.assertIn("grid-template-columns: repeat(4, 1fr);", css)
        self.assertIn("/api/conversation/ask", js)
        self.assertIn("/api/vocalizer/requests/", js)
        self.assertIn("HA ACCEPTED", js)
        self.assertIn("TIMEOUT (NO RETRY)", js)
        self.assertIn("NIGHT MUTE", js)
        # Never claim verified audio playback in UI badges
        self.assertNotIn("PLAYBACK CONFIRMED", js)
        self.assertNotIn("dom.convInput.disabled = !coreCommandsAllowed", js)


if __name__ == "__main__":
    unittest.main()
