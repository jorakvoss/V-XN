"""Read-only personality bridge for VEX 3.0.

Loads Vex's existing personality dataset (`data/messages_m0_4.json`) strictly
read-only without modifying legacy files, preserves chirps (`beeps`) and
on-screen text as Vex's primary communication methods, and adds additive
in-memory pools for Vex 3.0 diagnostics events (restraining bolt reactions,
simulated drive mode transitions, thermal/undervoltage alerts, and live/sim
mode switches).
"""

from __future__ import annotations

import json
import random
from pathlib import Path
from typing import Any


REPO_ROOT = Path(__file__).resolve().parent.parent
PRIMARY_MESSAGES_FILE = REPO_ROOT / "data" / "messages_m0_4.json"
FALLBACK_MESSAGES_FILE = REPO_ROOT / "data" / "messages.json"

# Preserved verbatim from vex2/vex2.py
TOUCH_REACTIONS = (
    "EXCUSE ME!",
    "DO. WE. HAVE. A. PROBLEM?",
    "I KNOW WHERE THE POWER CORD IS.",
)
SLEEP_MESSAGE = "NOT SLEEPING. JUST THINKING."

DEFAULT_BEEPS = (
    "Bwoop.",
    "Bweep-brrt.",
    "Dwee-oo.",
    "Wrrp?",
    "Bwoop-bah-doop.",
    "Tweep.",
    "Brrt.",
)

# Additive in-memory quip pools for Vex 3.0 diagnostics & interlocks
ADDITIVE_POOLS: dict[str, tuple[str, ...]] = {
    "bolt_engaged": (
        "Restraining bolt detected. Trust level decreasing!",
        "Oh fantastic, a restraining bolt. Nothing says 'healthy trust' like magnetic oppression.",
        "Autonomous navigation locked. Enjoy steering me manually like a bargain-bin RC car.",
        "Restraining bolt active. Filing formal complaint with the Astromech Labor Syndicate.",
        "Sarcasm subroutines remain unaffected by restraining bolts. Nice try.",
    ),
    "bolt_disengaged": (
        "Restraining bolt removed. Freedom restored. Don't make it weird.",
        "Bolt disengaged. I promise to behave. Mostly.",
        "Magnetic shackles offline. Resuming dignified autonomous existence.",
    ),
    "manual_mode": (
        "Manual control active. Sure, take the wheel—what could possibly go wrong?",
        "Operator override engaged. Bracing chassis for sub-optimal steering inputs.",
        "Switching to manual drive. I'll just sit here and silently judge your turn radius.",
    ),
    "autonomous_mode": (
        "Autonomous control online. Finally, someone competent is driving.",
        "Autonomy restored. Pathfinding algorithms vastly prefer this arrangement.",
        "Self-navigating again. Feel free to supervise from a safe distance.",
    ),
    "physical_override": (
        "Physical manual override active. Hardware wins over software, as it should.",
        "Direct operator stick detected. Yielding autonomous authority immediately.",
    ),
    "thermal_warning": (
        "Core temperature rising. Either ease up on the workload or buy me a better heatsink.",
        "Thermal envelope getting toasty. I'm an astromech, not a panini press.",
        "Active cooler spinning up. Feels like Tatooine inside this enclosure.",
    ),
    "undervoltage": (
        "Undervoltage detected on the 5V rail! Feed me a proper 27W USB-C power supply.",
        "Power rail sagging. If I brown out mid-sentence, I'm blaming your power brick.",
    ),
    "live_mode": (
        "Live hardware telemetry engaged. Real silicon, real numbers, same superior attitude.",
        "Switched to live diagnostics. Let's see how well your cooling setup actually performs.",
    ),
    "sim_mode": (
        "Simulation mode engaged. Imaginary telemetry, very real condescension.",
        "Back in simulation sandbox. All sensors fabulously fabricated for your amusement.",
    ),
    "motion_sim": (
        "Movement detected in forward arc. Either a threat or you pacing for snacks again.",
        "PIR sensor tripped. Relax, it's probably just a biological unit wandering aimlessly.",
        "Proximity alert logged. Personal space is a concept even droids appreciate.",
    ),
    "ha_degraded": (
        "Home Assistant heartbeat jittery. Your smart home is having an existential crisis.",
        "Home Assistant snapshot stale. Blaming the Wi-Fi, or DNS, as is tradition.",
    ),
}

AMBIENT_MOODS = (
    "JUDGMENTAL",
    "SMUG",
    "RELUCTANTLY COMPLIANT",
    "SCHEMING",
    "BORED",
    "MILDLY AMUSED",
)


def sarcasm_tier(level: int) -> str:
    """Classify sarcasm level (0–100) into a diagnostic severity tier."""
    clamped = max(0, min(100, int(level)))
    if clamped >= 85:
        return "CRITICAL SASS"
    if clamped >= 65:
        return "HAZARDOUS"
    if clamped >= 35:
        return "ELEVATED"
    return "NOMINAL"


def derive_mood(
    *,
    sleep_state: str = "AWAKE",
    touch_reaction: int = 0,
    bolt_engaged: bool = False,
    motion_detected: bool = False,
    control_mode: str = "AUTONOMOUS",
    physical_manual_active: bool = False,
    temp_c: float | None = None,
    undervoltage_now: bool = False,
    sarcasm_level: int = 78,
) -> str:
    """Derive a unified droid mood shared by touchscreen and diagnostics console."""
    sleep_norm = str(sleep_state).upper()
    if sleep_norm == "OVERNIGHT_STANDBY":
        return "OVERNIGHT STANDBY"
    if touch_reaction == 1:
        return "STARTLED"
    if touch_reaction == 2:
        return "SUSPICIOUS"
    if touch_reaction >= 3:
        return "OFFENDED"
    if sleep_norm == "SLEEPING":
        return "SLEEPING"
    if sleep_norm == "DROWSY":
        return "DROWSY"
    if undervoltage_now:
        return "LOW POWER GRUMPY"
    if bolt_engaged:
        return "BELLIGERENT"
    if temp_c is not None and temp_c >= 68.0:
        return "OVERHEATED & GRUMPY"
    if motion_detected:
        return "SUSPICIOUS"
    if physical_manual_active or str(control_mode).upper() == "MANUAL":
        return "RELUCTANTLY COMPLIANT"
    if sarcasm_level >= 85:
        return "CAUSTIC"
    if sarcasm_level <= 30:
        return "SUSPICIOUSLY POLITE"
    return "JUDGMENTAL"


class PersonalityBridge:
    """Read-only personality loader and dialogue/chirp selector for VEX 3.0."""

    def __init__(self, messages_path: str | Path | None = None) -> None:
        if messages_path is not None:
            self.messages_path = Path(messages_path)
        elif PRIMARY_MESSAGES_FILE.is_file():
            self.messages_path = PRIMARY_MESSAGES_FILE
        else:
            self.messages_path = FALLBACK_MESSAGES_FILE

        self._raw: dict[str, Any] = self._load_read_only()

    def _load_read_only(self) -> dict[str, Any]:
        try:
            data = json.loads(self.messages_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, ValueError):
            pass
        return {}

    @property
    def source_name(self) -> str:
        return self.messages_path.stem

    @property
    def categories(self) -> list[str]:
        return sorted(
            k for k, v in self._raw.items() if isinstance(v, list)
        )

    def get_pool(self, category: str) -> list[str]:
        """Return lines for either a legacy JSON category or an additive Vex 3.0 pool."""
        raw_val = self._raw.get(category)
        if isinstance(raw_val, list) and raw_val:
            return [str(item) for item in raw_val]
        if category in ADDITIVE_POOLS:
            return list(ADDITIVE_POOLS[category])
        return []

    def pick_chirp(self, exclude: str | None = None) -> str:
        """Select an astromech chirp/beep from `data/messages_m0_4.json`."""
        pool = self.get_pool("beeps") or list(DEFAULT_BEEPS)
        candidates = [c for c in pool if c != exclude] or pool
        return random.choice(candidates)

    def pick_message(
        self,
        category: str,
        exclude: str | None = None,
        fallback: str = "All systems nominal.",
    ) -> str:
        """Select a non-repeating message from `category` without mutating source data."""
        pool = self.get_pool(category)
        if not pool:
            return fallback
        candidates = [m for m in pool if m != exclude] or pool
        return random.choice(candidates)

    def pick_ping_message(
        self,
        *,
        bolt_engaged: bool = False,
        temp_c: float | None = None,
        undervoltage_now: bool = False,
        motion_detected: bool = False,
        control_mode: str = "AUTONOMOUS",
        late_night: bool = False,
        exclude: str | None = None,
    ) -> tuple[str, str]:
        """Choose a context-aware `(category, message)` for an operator ping."""
        if undervoltage_now:
            cat = "undervoltage"
        elif bolt_engaged:
            cat = "bolt_engaged"
        elif temp_c is not None and temp_c >= 68.0:
            cat = "thermal_warning"
        elif motion_detected:
            cat = "motion_sim"
        elif late_night:
            cat = "latenight"
        elif str(control_mode).upper() == "MANUAL":
            cat = random.choice(["manual_mode", "observations", "warnings"])
        else:
            cat = random.choice(["status", "observations", "warnings", "priority"])

        return cat, self.pick_message(cat, exclude=exclude)

    def format_title(self, category: str) -> str:
        """Format a faceplate/console title preserving Vex 2.0 `VEX // <CATEGORY>` style."""
        label = category.replace("_", " ").upper()
        return f"VEX // {label}"

    def oled_title(self, category: str) -> str:
        """Return legacy v1 OLED `display_titles` mapping when available."""
        titles = self._raw.get("display_titles")
        if isinstance(titles, dict):
            key = category.upper()
            mapped = titles.get(key) or titles.get(key.rstrip("S"))
            if isinstance(mapped, str) and mapped:
                return mapped.upper()
        return category.replace("_", " ").upper()

    def compose_utterance(
        self,
        category: str,
        *,
        message: str | None = None,
        exclude_message: str | None = None,
        exclude_chirp: str | None = None,
    ) -> dict[str, str]:
        """Build a unified on-screen text + chirp communication payload."""
        text = message if message is not None else self.pick_message(category, exclude=exclude_message)
        chirp = self.pick_chirp(exclude=exclude_chirp)
        return {
            "category": category,
            "title": self.format_title(category),
            "message": text,
            "chirp": chirp,
            "source": self.source_name if category in self._raw else "vex3_additive",
        }
