"""Regression tests for VEX 3.0 Maintenance Patch 01: System Event Log.

Verifies:
- Chronological ordering (oldest top, newest bottom) across Vex Core & Console
- Exact reproduction fix: console init event does not stay pinned at the bottom
- Midnight rollover chronological accuracy via epoch ts_ns
- Rolling RAM buffer strictly capped at 100 events with oldest eviction
- Stable unique event IDs across sources/restarts and duplicate prevention
- Continued event delivery and change detection when buffer is saturated at 100
- Frontend auto-scroll, manual scroll preservation, resume on AUTO, and 100 cap
"""

from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(REPO_ROOT), str(REPO_ROOT / "vex2")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import vex2 as vex_core
from vex3.engine import VexConsoleEngine
from vex3.ha_reader import HomeAssistantReader
from vex3.state_bus import MAX_EVENTS, StateBus, make_event, merge_events


class TestEventLogPatch01(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.bus = StateBus(self.tmp_path / "run_vex")
        self.ha = HomeAssistantReader(enabled=False)
        self._orig_day = os.environ.get("VEX_FORCE_DAY")
        os.environ["VEX_FORCE_DAY"] = "1"

    def tearDown(self) -> None:
        if self._orig_day is None:
            os.environ.pop("VEX_FORCE_DAY", None)
        else:
            os.environ["VEX_FORCE_DAY"] = self._orig_day
        self._tmp.cleanup()

    def test_chronological_ordering_console_init_moves_above_newer_core_events(self) -> None:
        """Exact bug regression: 11:25:21 console init must appear ABOVE 11:39:40 Vex event."""
        base_ns = 1_766_939_121_000_000_000  # 11:25:21
        console_init = make_event(
            "console",
            1,
            "OK",
            "CONSOLE",
            "VEX 3.0 diagnostics console initialized",
            session_id="cons1111",
            ts_ns=base_ns,
            timestamp="11:25:21",
        )
        core_boot = make_event(
            "core",
            1,
            "OK",
            "CORE",
            "VEX core runtime initialized",
            session_id="core2222",
            ts_ns=base_ns - 5_000_000_000,
            timestamp="11:25:16",
        )
        core_later = make_event(
            "core",
            2,
            "VEX",
            "VOCAL",
            "Vex personality event",
            session_id="core2222",
            ts_ns=base_ns + 859_000_000_000,  # +14m19s -> 11:39:40
            timestamp="11:39:40",
        )

        merged = merge_events([core_boot, core_later], [console_init], limit=MAX_EVENTS)
        self.assertEqual(
            [e["message"] for e in merged],
            [
                "VEX core runtime initialized",
                "VEX 3.0 diagnostics console initialized",
                "Vex personality event",
            ],
        )
        # Oldest at index 0 (top), newest at index -1 (bottom)
        self.assertEqual(merged[0]["timestamp"], "11:25:16")
        self.assertEqual(merged[-1]["timestamp"], "11:39:40")

    def test_midnight_rollover_chronological_order(self) -> None:
        t_before = 1_766_966_399_000_000_000  # 23:59:59
        t_after = t_before + 2_000_000_000    # 00:00:01 next day
        e1 = make_event("core", 1, "INFO", "SYS", "Before midnight", session_id="s1", ts_ns=t_before, timestamp="23:59:59")
        e2 = make_event("console", 1, "INFO", "SYS", "After midnight", session_id="s2", ts_ns=t_after, timestamp="00:00:01")
        merged = merge_events([e2], [e1], limit=MAX_EVENTS)
        self.assertEqual([e["message"] for e in merged], ["Before midnight", "After midnight"])

    def test_rolling_100_event_buffer_evicts_oldest_and_keeps_delivering(self) -> None:
        self.assertEqual(MAX_EVENTS, 100)
        base_ns = 1_766_940_000_000_000_000

        # Early console initialization event
        console_events = [
            make_event(
                "console",
                1,
                "OK",
                "CONSOLE",
                "VEX 3.0 diagnostics console initialized",
                session_id="cons1",
                ts_ns=base_ns,
            )
        ]
        # 130 newer core events (total 131 -> oldest 31, including console init, must be evicted)
        core_events = [
            make_event(
                "core",
                i,
                "INFO",
                "VOCAL",
                f"Core event #{i}",
                session_id="core1",
                ts_ns=base_ns + i * 1_000_000_000,
            )
            for i in range(1, 131)
        ]

        merged = merge_events(core_events, console_events, limit=MAX_EVENTS)
        self.assertEqual(len(merged), 100)
        self.assertEqual(merged[0]["message"], "Core event #31")
        self.assertEqual(merged[-1]["message"], "Core event #130")
        self.assertNotIn(
            "VEX 3.0 diagnostics console initialized",
            [e["message"] for e in merged],
        )

        # Continued delivery after saturation: add 3 more events
        for i in range(131, 134):
            core_events.append(
                make_event(
                    "core",
                    i,
                    "VEX",
                    "VOCAL",
                    f"Core event #{i}",
                    session_id="core1",
                    ts_ns=base_ns + i * 1_000_000_000,
                )
            )
        merged2 = merge_events(core_events, console_events, limit=MAX_EVENTS)
        self.assertEqual(len(merged2), 100)
        self.assertEqual(merged2[0]["message"], "Core event #34")
        self.assertEqual(merged2[-1]["message"], "Core event #133")
        self.assertNotEqual([e["id"] for e in merged], [e["id"] for e in merged2])

    def test_duplicate_prevention_and_stable_unique_ids_across_restarts(self) -> None:
        base_ns = 1_766_940_000_000_000_000
        e1 = make_event("core", 1, "OK", "CORE", "Boot 1", session_id="bootAAAA", ts_ns=base_ns)
        # Same seq=1 after core restart gets a different session_id -> distinct ID, not collided!
        e2 = make_event("core", 1, "OK", "CORE", "Boot 2", session_id="bootBBBB", ts_ns=base_ns + 5_000_000_000)

        self.assertNotEqual(e1["id"], e2["id"])

        # Passing duplicate copies of e1 and e2 must yield exactly 2 unique entries
        merged = merge_events([e1, e1, e2], [e1, e2], limit=MAX_EVENTS)
        self.assertEqual(len(merged), 2)
        self.assertEqual([e["id"] for e in merged], [e1["id"], e2["id"]])

    def test_live_engine_and_vex_core_chronological_saturation_end_to_end(self) -> None:
        # Console starts first (logs "VEX 3.0 diagnostics console initialized")
        engine = VexConsoleEngine(initial_mode="live", state_bus=self.bus, ha_reader=self.ha)
        time.sleep(0.01)

        # Vex Core starts after console and emits newer events
        vex = vex_core.Vex(state_bus=self.bus, auto_detect_touch=False)
        vex._log_event("VEX", "VOCAL", "Newer Vex personality event")
        vex.publish_state(1.0, overnight=False, standby=False, force=True)

        snap = engine.get_snapshot()
        msgs = [e["message"] for e in snap["events"]]
        idx_console = msgs.index("VEX 3.0 diagnostics console initialized")
        idx_newer = msgs.index("Newer Vex personality event")
        self.assertLess(idx_console, idx_newer)
        self.assertEqual(msgs[-1], "Newer Vex personality event")

        # Saturate Vex Core past 100 events and confirm rolling cap + continued delivery
        for i in range(1, 120):
            vex._log_event("INFO", "SYS", f"Burst event #{i}")
        vex.publish_state(2.0, overnight=False, standby=False, force=True)

        snap_full = engine.get_snapshot()
        self.assertEqual(len(snap_full["events"]), 100)
        # Strict monotonic non-decreasing ts_ns across all 100 events
        ts_list = [e["ts_ns"] for e in snap_full["events"]]
        self.assertEqual(ts_list, sorted(ts_list))
        # Unique IDs with zero duplicates
        ids = [e["id"] for e in snap_full["events"]]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(snap_full["events"][-1]["message"], "Burst event #119")
        # Old console init event rolled off once 100 newer events arrived
        self.assertNotIn("VEX 3.0 diagnostics console initialized", [e["message"] for e in snap_full["events"]])

        # Emit one more event while saturated -> must arrive at bottom
        vex._log_event("VEX", "VOCAL", "Post-saturation event #120")
        vex.publish_state(3.0, overnight=False, standby=False, force=True)
        snap_next = engine.get_snapshot()
        self.assertEqual(len(snap_next["events"]), 100)
        self.assertEqual(snap_next["events"][-1]["message"], "Post-saturation event #120")

    def test_frontend_auto_scroll_manual_preservation_and_100_cap_contracts(self) -> None:
        js = (REPO_ROOT / "vex3" / "static" / "js" / "console.js").read_text(encoding="utf-8")
        # 100-event cap & full-list ID comparison (detects changes when full)
        self.assertIn("const MAX_LOG_EVENTS = 100;", js)
        self.assertIn("sameEventIds(state.renderedEventIds, nextIds)", js)
        self.assertIn("findRollingOverlap", js)
        self.assertIn("row.dataset.eventId = id;", js)
        # Auto-scroll enabled scrolls to bottom
        self.assertIn("if (state.autoScroll) {\n      dom.eventLog.scrollTop = dom.eventLog.scrollHeight;", js)
        # Manual scroll anchor preserved when AUTO is disabled
        self.assertIn("if (!state.autoScroll && dom.eventLog.children.length > 0)", js)
        self.assertIn("savedScrollTop = dom.eventLog.scrollTop;", js)
        # Re-enabling AUTO immediately resumes scrolling to newest event
        self.assertIn(
            'dom.btnAutoScroll.addEventListener("click", () => {\n'
            "      state.autoScroll = !state.autoScroll;\n"
            '      dom.btnAutoScroll.classList.toggle("btn-tiny-active", state.autoScroll);\n'
            '      dom.btnAutoScroll.textContent = state.autoScroll ? "AUTO" : "PAUSED";\n'
            "      if (state.autoScroll) {\n"
            "        dom.eventLog.scrollTop = dom.eventLog.scrollHeight;",
            js,
        )


if __name__ == "__main__":
    unittest.main()
