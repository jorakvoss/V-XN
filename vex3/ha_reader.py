"""Read-only Home Assistant snapshot reader for VEX 3.0 Diagnostics Console.

Reads ONLY local files written by `vex2/ha_monitor/monitor.py` and
`vex2/ha_awareness.py`:
- `vex2/ha_monitor/status.json`
- `vex2/ha_monitor/awareness_state.json`

Security & Privacy guarantees:
- Zero outbound HTTP/network calls and zero HA token/credential reads.
- Controlled by `VEX_ENABLE_HA` (defaults to `true`).
- Accurately distinguishes:
  - `DISABLED`: intentionally disabled via `VEX_ENABLE_HA=false`
  - `DISCONNECTED`: enabled, but snapshot file missing or malformed
  - `STALE`: snapshot exists but exceeds MAX_AGE_SECONDS (180s)
  - `CONNECTED`: snapshot exists and is fresh (0 <= age <= 180s)
- Enforces Vex 2.0's privacy exclusions: bedrooms, cameras, smoke, CO, and
  safety node entities are NEVER exposed in casual/console entity summaries.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_STATUS_FILE = REPO_ROOT / "vex2" / "ha_monitor" / "status.json"
DEFAULT_MEMORY_FILE = REPO_ROOT / "vex2" / "ha_monitor" / "awareness_state.json"
MAX_AGE_SECONDS = 180.0

# Mirror vex2/ha_awareness.py privacy exclusions strictly
PRIVACY_EXCLUDED_KEYS = frozenset(
    {
        "bedroom_temperature",
        "bedroom_light",
        "bedroom_motion",
        "bedroom_occupancy",
        "smoke_detector",
        "co_detector",
        "safety_node",
    }
)
PRIVACY_EXCLUDED_SUBSTRINGS = ("bedroom", "camera", "smoke", "co_detector")


def parse_enable_ha(
    explicit: bool | None = None,
    env: dict[str, str] | None = None,
) -> bool:
    """Resolve `VEX_ENABLE_HA`, defaulting to True."""
    if explicit is not None:
        return bool(explicit)
    source = os.environ if env is None else env
    raw = source.get("VEX_ENABLE_HA", "true").strip().lower()
    return raw not in ("0", "false", "no", "off")


def is_privacy_excluded(entity_key: str) -> bool:
    """Return True if an entity key falls under Vex's privacy exclusions."""
    low = str(entity_key).lower()
    if low in PRIVACY_EXCLUDED_KEYS:
        return True
    return any(tok in low for tok in PRIVACY_EXCLUDED_SUBSTRINGS)


class HomeAssistantReader:
    """Read-only interpreter for local V-XN Home Assistant snapshots."""

    def __init__(
        self,
        *,
        enabled: bool | None = None,
        status_file: str | Path | None = None,
        memory_file: str | Path | None = None,
        max_age_seconds: float = MAX_AGE_SECONDS,
    ) -> None:
        self.enabled = parse_enable_ha(explicit=enabled)
        env_status = os.environ.get("VEX_HA_STATUS_FILE", "").strip()
        env_memory = os.environ.get("VEX_HA_MEMORY_FILE", "").strip()
        if status_file is not None:
            self.status_file = Path(status_file)
        elif env_status:
            self.status_file = Path(env_status)
        else:
            self.status_file = DEFAULT_STATUS_FILE

        if memory_file is not None:
            self.memory_file = Path(memory_file)
        elif env_memory:
            self.memory_file = Path(env_memory)
        else:
            self.memory_file = DEFAULT_MEMORY_FILE
        self.max_age_seconds = float(max_age_seconds)

    def _read_awareness_summary(self) -> dict[str, Any]:
        if not self.memory_file.is_file():
            return {"pending_events": 0, "tracked_alerts": []}
        try:
            mem = json.loads(self.memory_file.read_text(encoding="utf-8"))
            if not isinstance(mem, dict):
                return {"pending_events": 0, "tracked_alerts": []}
        except (OSError, ValueError):
            return {"pending_events": 0, "tracked_alerts": []}

        events = mem.get("events")
        pending = len(events) if isinstance(events, list) else 0
        tracked_alerts: list[dict[str, str]] = []
        tracked = mem.get("tracked")
        if isinstance(tracked, dict):
            for key, entry in tracked.items():
                if is_privacy_excluded(key) or not isinstance(entry, dict):
                    continue
                confirmed = str(entry.get("confirmed", "unknown"))
                if confirmed != "available":
                    tracked_alerts.append({"entity": key, "status": confirmed})
        return {"pending_events": pending, "tracked_alerts": tracked_alerts}

    def read(self) -> dict[str, Any]:
        """Return structured HA status distinguishing DISABLED/DISCONNECTED/STALE/CONNECTED."""
        if not self.enabled:
            return {
                "enabled": False,
                "status": "DISABLED",
                "data_state": "DISABLED",
                "connected": False,
                "stale": False,
                "disconnected": False,
                "disabled": True,
                "snapshot_age_s": None,
                "latency_ms": None,
                "entities_synced": None,
                "entities_available": None,
                "entities_total": None,
                "endpoint": "Disabled (VEX_ENABLE_HA=false)",
                "simulated": False,
                "source": "disabled",
                "summary": {},
                "pending_events": 0,
                "tracked_alerts": [],
            }

        if not self.status_file.is_file():
            return {
                "enabled": True,
                "status": "DISCONNECTED",
                "data_state": "UNAVAILABLE",
                "connected": False,
                "stale": False,
                "disconnected": True,
                "disabled": False,
                "snapshot_age_s": None,
                "latency_ms": None,
                "entities_synced": None,
                "entities_available": None,
                "entities_total": None,
                "endpoint": "Local snapshot missing",
                "simulated": False,
                "source": "ha_monitor",
                "summary": {},
                "pending_events": 0,
                "tracked_alerts": [],
            }

        try:
            report = json.loads(self.status_file.read_text(encoding="utf-8"))
            if not isinstance(report, dict):
                raise ValueError("Invalid report type")
            updated_raw = report["updated"]
            updated_dt = datetime.fromisoformat(updated_raw)
            if updated_dt.tzinfo is None:
                raise ValueError("Snapshot timestamp missing timezone")
            entities = report["entities"]
            if not isinstance(entities, dict):
                raise ValueError("Invalid entities map")
        except (OSError, ValueError, KeyError, TypeError):
            return {
                "enabled": True,
                "status": "DISCONNECTED",
                "data_state": "UNAVAILABLE",
                "connected": False,
                "stale": False,
                "disconnected": True,
                "disabled": False,
                "snapshot_age_s": None,
                "latency_ms": None,
                "entities_synced": None,
                "entities_available": None,
                "entities_total": None,
                "endpoint": "Local snapshot unreadable",
                "simulated": False,
                "source": "ha_monitor",
                "summary": {},
                "pending_events": 0,
                "tracked_alerts": [],
            }

        age_s = (datetime.now(timezone.utc) - updated_dt).total_seconds()
        is_fresh = 0.0 <= age_s <= self.max_age_seconds

        # Build privacy-filtered summary (never expose bedrooms/cameras/smoke/CO)
        safe_summary: dict[str, dict[str, Any]] = {}
        for key, item in entities.items():
            if is_privacy_excluded(key) or not isinstance(item, dict):
                continue
            safe_summary[key] = {
                "state": item.get("state"),
                "unit": item.get("unit", ""),
                "available": bool(item.get("available", False)),
            }

        total_count = int(report.get("total", len(entities)))
        avail_count = int(report.get("available", sum(1 for v in entities.values() if isinstance(v, dict) and v.get("available"))))
        awareness = self._read_awareness_summary()

        return {
            "enabled": True,
            "status": "CONNECTED" if is_fresh else "STALE",
            "data_state": "LIVE" if is_fresh else "STALE",
            "connected": is_fresh,
            "stale": not is_fresh,
            "disconnected": False,
            "disabled": False,
            "snapshot_age_s": round(max(0.0, age_s), 1),
            "latency_ms": None,
            "entities_synced": avail_count,
            "entities_available": avail_count,
            "entities_total": total_count,
            "endpoint": "Local HA snapshot (read-only)",
            "simulated": False,
            "source": "ha_monitor",
            "summary": safe_summary,
            "pending_events": awareness["pending_events"],
            "tracked_alerts": awareness["tracked_alerts"],
        }
