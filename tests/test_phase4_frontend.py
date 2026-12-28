"""Phase 4 frontend contract & regression tests for VEX 3.0 Diagnostics Console."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
VEX3_DIR = REPO_ROOT / "vex3"


class TestPhase4Frontend(unittest.TestCase):
    def setUp(self) -> None:
        self.html = (VEX3_DIR / "templates" / "index.html").read_text(encoding="utf-8")
        self.css = (VEX3_DIR / "static" / "css" / "style.css").read_text(encoding="utf-8")
        self.js = (VEX3_DIR / "static" / "js" / "console.js").read_text(encoding="utf-8")
        self.app = (VEX3_DIR / "app.py").read_text(encoding="utf-8")

    def test_all_js_element_ids_exist_in_html(self) -> None:
        html_ids = set(re.findall(r'id="([^"]+)"', self.html))
        js_ids = set(re.findall(r'getElementById\("([^"]+)"\)', self.js))
        missing = js_ids - html_ids
        self.assertFalse(missing, f"Missing HTML IDs referenced by console.js: {missing}")

    def test_all_api_routes_exist_in_app(self) -> None:
        app_routes = set(re.findall(r'@flask_app\.route\("([^"]+)"', self.app))
        js_routes = set(re.findall(r'"(/api/[a-zA-Z0-9_/-]+)"', self.js))
        missing = js_routes - app_routes
        self.assertFalse(missing, f"Missing Flask routes called by console.js: {missing}")
        # Verify command ack polling endpoint is present
        self.assertIn("/api/commands/<command_id>", app_routes)
        self.assertIn("/api/commands/", self.js)

    def test_css_and_js_syntax_balance_and_responsive_breakpoints(self) -> None:
        self.assertEqual(self.css.count("{"), self.css.count("}"), "Unbalanced CSS braces")
        self.assertEqual(self.js.count("{"), self.js.count("}"), "Unbalanced JS braces")
        self.assertEqual(self.js.count("("), self.js.count(")"), "Unbalanced JS parens")
        self.assertEqual(self.js.count("["), self.js.count("]"), "Unbalanced JS brackets")

        # 1920x1080 HP E223 primary layout, mobile layout, and 480x320 touchscreen layout
        self.assertIn("min-width: 1440px", self.css)
        self.assertIn("max-width: 740px", self.css)
        self.assertIn("max-width: 520px", self.css)
        self.assertIn("max-height: 360px", self.css)
        self.assertIn("prefers-reduced-motion", self.css)

    def test_data_states_acks_core_offline_and_low_cpu_guards(self) -> None:
        # All 5 data-state badge classes present
        for cls in (".ds-live", ".ds-sim", ".ds-stale", ".ds-unavailable", ".ds-disabled"):
            self.assertIn(cls, self.css)

        # Command acknowledgment UI & non-optimistic handling present
        self.assertIn("pollPendingAck", self.js)
        self.assertIn("showAck", self.js)
        self.assertIn("DEFERRED_OVERNIGHT", self.js)

        # Core offline disabling of core-dependent commands present
        self.assertIn("coreCommandsAllowed", self.js)
        self.assertIn("core-offline-banner", self.html)

        # Low-CPU Raspberry Pi 5 guards: visibility-aware polling + throttled scope (no 60 FPS rAF loop)
        self.assertIn("visibilitychange", self.js)
        self.assertIn("SCOPE_FPS_MS", self.js)
        self.assertNotIn("function animationLoop()", self.js)


if __name__ == "__main__":
    unittest.main()
