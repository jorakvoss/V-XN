"""Atomic tmpfs-backed shared state bus and validated command queue for VEX 3.0.

Architecture:
- Single hardware owner (vex2.py) writes state snapshots atomically to
  `<state_dir>/state.json` and polls `<state_dir>/commands/` non-blockingly.
- Diagnostics console (Flask) reads `state.json` read-only, enqueues strictly
  validated commands with unique IDs and expiration timestamps, and reads
  execution acknowledgments from `<state_dir>/acks/`.
- Defaults to RAM-backed `/run/vex` (when writable) or `/tmp/vex` to avoid
  microSD wear on Raspberry Pi 5.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
import uuid
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


SCHEMA_VERSION = 1
DEFAULT_STALE_SECONDS = 5.0
DEFAULT_COMMAND_TTL_SECONDS = 15.0
MIN_COMMAND_TTL_SECONDS = 1.0
MAX_COMMAND_TTL_SECONDS = 120.0
MAX_ACK_FILES = 100
MAX_EVENTS = 100
MAX_SEEN_COMMAND_IDS = 512

VALID_ACK_STATUSES = frozenset(
    {"EXECUTED", "DENIED", "EXPIRED", "REJECTED", "DEFERRED_OVERNIGHT"}
)

ALLOWED_COMMANDS = frozenset(
    {"ping", "set_control_mode", "toggle_bolt", "set_sarcasm", "wake", "display_reply"}
)

VALID_EXPRESSIONS = frozenset(
    {"NEUTRAL", "AMUSED", "SMUG", "SUSPICIOUS", "ANNOYED", "ALERT"}
)
VALID_CONV_SOURCES = frozenset({"console_text", "voice_assist"})


class CommandValidationError(ValueError):
    """Raised when an incoming command fails schema or bounds validation."""


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def utcnow_iso() -> str:
    return utcnow().isoformat()


def make_event(
    source: str,
    seq: int,
    level: str,
    subsystem: str,
    message: str,
    *,
    session_id: str | None = None,
    ts_ns: int | None = None,
    timestamp: str | None = None,
) -> dict[str, Any]:
    """Create a chronologically sortable event with a stable unique identifier."""
    now_ns = time.time_ns() if ts_ns is None else int(ts_ns)
    if timestamp is None:
        display_ts = datetime.fromtimestamp(now_ns / 1_000_000_000).strftime("%H:%M:%S")
    else:
        display_ts = str(timestamp)
    sess = session_id or "default"
    event_id = f"{source}:{sess}:{int(seq)}"
    return {
        "id": event_id,
        "seq": int(seq),
        "source": str(source),
        "ts_ns": now_ns,
        "timestamp": display_ts,
        "level": str(level),
        "subsystem": str(subsystem),
        "message": str(message),
    }


def _event_sort_key(evt: dict[str, Any], arrival_index: int) -> tuple[int, int, str, int]:
    raw_ts = evt.get("ts_ns")
    ts_val = int(raw_ts) if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool) else 0
    raw_seq = evt.get("seq")
    seq_val = int(raw_seq) if isinstance(raw_seq, int) and not isinstance(raw_seq, bool) else arrival_index
    eid = str(evt.get("id", ""))
    return (ts_val, seq_val, eid, arrival_index)


def merge_events(
    *streams: Any,
    limit: int = MAX_EVENTS,
) -> list[dict[str, Any]]:
    """Merge, deduplicate by stable ID, sort chronologically, and cap to `limit`.

    Ordering: oldest event first (top), newest event last (bottom).
    Automatically discards the oldest events once capacity (`limit`) is reached.
    """
    deduped: dict[str, tuple[int, dict[str, Any]]] = {}
    arrival = 0

    for stream in streams:
        if not stream:
            continue
        for evt in stream:
            if not isinstance(evt, dict):
                continue
            raw_id = evt.get("id")
            if raw_id is None or str(raw_id).strip() == "":
                key = f"anon:{evt.get('ts_ns', 0)}:{evt.get('timestamp', '')}:{evt.get('subsystem', '')}:{evt.get('message', '')}"
            else:
                key = str(raw_id)
            if key not in deduped:
                deduped[key] = (arrival, evt)
            arrival += 1

    ordered = sorted(
        deduped.values(),
        key=lambda item: _event_sort_key(item[1], item[0]),
    )
    events = [item[1] for item in ordered]
    cap = max(1, int(limit))
    return events[-cap:]


def resolve_state_dir(override: str | Path | None = None) -> Path:
    """Select the runtime shared-state directory (preferring tmpfs /run/vex)."""
    if override is not None:
        return Path(override)

    env_dir = os.environ.get("VEX_STATE_DIR", "").strip()
    if env_dir:
        return Path(env_dir)

    run_vex = Path("/run/vex")
    if run_vex.is_dir() and os.access(run_vex, os.W_OK | os.X_OK):
        return run_vex

    run_root = Path("/run")
    if run_root.is_dir() and os.access(run_root, os.W_OK | os.X_OK):
        return run_vex

    return Path(tempfile.gettempdir()) / "vex"


def atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    """Atomically write JSON to `path` using a same-directory temp file + rename."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_name = f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    tmp_path = path.parent / tmp_name
    try:
        tmp_path.write_text(
            json.dumps(data, indent=2, sort_keys=False),
            encoding="utf-8",
        )
        tmp_path.replace(path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def validate_command_payload(action: Any, payload: Any) -> dict[str, Any]:
    """Strictly validate a command action and its payload.

    Returns a normalized copy of the payload or raises CommandValidationError.
    """
    if not isinstance(action, str) or action not in ALLOWED_COMMANDS:
        raise CommandValidationError(
            f"Unsupported command action: {action!r}. "
            f"Allowed: {sorted(ALLOWED_COMMANDS)}"
        )

    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        raise CommandValidationError("Command payload must be a JSON object")

    if action in ("ping", "wake"):
        if payload:
            raise CommandValidationError(
                f"Command '{action}' does not accept payload keys: {sorted(payload.keys())}"
            )
        return {}

    if action == "set_control_mode":
        allowed_keys = {"mode"}
        extra = set(payload.keys()) - allowed_keys
        if extra:
            raise CommandValidationError(f"Unexpected payload keys: {sorted(extra)}")
        mode = payload.get("mode")
        if not isinstance(mode, str) or mode.upper() not in ("AUTONOMOUS", "MANUAL"):
            raise CommandValidationError("mode must be 'AUTONOMOUS' or 'MANUAL'")
        return {"mode": mode.upper()}

    if action == "toggle_bolt":
        allowed_keys = {"engaged"}
        extra = set(payload.keys()) - allowed_keys
        if extra:
            raise CommandValidationError(f"Unexpected payload keys: {sorted(extra)}")
        engaged = payload.get("engaged")
        if engaged is not None and not isinstance(engaged, bool):
            raise CommandValidationError("engaged must be a boolean or null")
        return {"engaged": engaged}

    if action == "set_sarcasm":
        allowed_keys = {"delta", "level"}
        extra = set(payload.keys()) - allowed_keys
        if extra:
            raise CommandValidationError(f"Unexpected payload keys: {sorted(extra)}")
        has_delta = "delta" in payload and payload["delta"] is not None
        has_level = "level" in payload and payload["level"] is not None
        if has_delta == has_level:
            raise CommandValidationError(
                "set_sarcasm requires exactly one of 'delta' or 'level'"
            )
        if has_delta:
            val = payload["delta"]
            if isinstance(val, bool) or not isinstance(val, int):
                raise CommandValidationError("delta must be an integer")
            if not (-25 <= val <= 25):
                raise CommandValidationError("delta must be between -25 and 25")
            return {"delta": val}
        val = payload["level"]
        if isinstance(val, bool) or not isinstance(val, int):
            raise CommandValidationError("level must be an integer")
        if not (0 <= val <= 100):
            raise CommandValidationError("level must be between 0 and 100")
        return {"level": val}

    if action == "display_reply":
        allowed_keys = {
            "turn_id",
            "question",
            "reply",
            "chirp",
            "expression",
            "mood",
            "source",
            "duration_s",
        }
        extra = set(payload.keys()) - allowed_keys
        if extra:
            raise CommandValidationError(f"Unexpected payload keys: {sorted(extra)}")

        turn_id = payload.get("turn_id")
        if not isinstance(turn_id, str) or not turn_id.strip() or len(turn_id.strip()) > 64:
            raise CommandValidationError("turn_id must be a non-empty string (<= 64 chars)")
        clean_turn_id = "".join(
            c for c in turn_id.strip() if c.isalnum() or c in (":", "-", "_")
        )
        if clean_turn_id != turn_id.strip():
            raise CommandValidationError("turn_id contains invalid characters")

        def _clean_text(val: Any, field: str, max_len: int, required: bool = True) -> str:
            if val is None and not required:
                return ""
            if not isinstance(val, str):
                raise CommandValidationError(f"{field} must be a string")
            cleaned = " ".join("".join(" " if ord(ch) < 32 or ord(ch) == 127 else ch for ch in val).split())
            if required and not cleaned:
                raise CommandValidationError(f"{field} cannot be empty")
            if len(cleaned) > max_len:
                raise CommandValidationError(f"{field} exceeds {max_len} characters")
            return cleaned

        question = _clean_text(payload.get("question"), "question", 200, required=True)
        reply = _clean_text(payload.get("reply"), "reply", 280, required=True)
        chirp = _clean_text(payload.get("chirp", ""), "chirp", 32, required=False)
        mood = _clean_text(payload.get("mood", ""), "mood", 32, required=False)

        expr_raw = payload.get("expression", "NEUTRAL")
        if not isinstance(expr_raw, str) or expr_raw.upper() not in VALID_EXPRESSIONS:
            raise CommandValidationError(
                f"expression must be one of {sorted(VALID_EXPRESSIONS)}"
            )
        expression = expr_raw.upper()

        src_raw = payload.get("source", "console_text")
        if not isinstance(src_raw, str) or src_raw not in VALID_CONV_SOURCES:
            raise CommandValidationError(
                f"source must be one of {sorted(VALID_CONV_SOURCES)}"
            )

        dur_raw = payload.get("duration_s", 8.0)
        if isinstance(dur_raw, bool) or not isinstance(dur_raw, (int, float)):
            raise CommandValidationError("duration_s must be a number")
        duration_s = float(dur_raw)
        if not (3.0 <= duration_s <= 15.0):
            raise CommandValidationError("duration_s must be between 3.0 and 15.0")

        return {
            "turn_id": clean_turn_id,
            "question": question,
            "reply": reply,
            "chirp": chirp,
            "expression": expression,
            "mood": mood,
            "source": src_raw,
            "duration_s": round(duration_s, 2),
        }

    raise CommandValidationError(f"Unhandled command action: {action!r}")


def build_default_state() -> dict[str, Any]:
    """Return a baseline schema-compliant VEX 3.0 shared state dictionary."""
    return {
        "schema_version": SCHEMA_VERSION,
        "updated_at": utcnow_iso(),
        "pid": os.getpid(),
        "core": {
            "status": "ONLINE",
            "fps": 0.0,
            "touch_device": None,
            "last_touch_at": None,
            "touch_reaction_level": 0,
        },
        "sleep": {
            "state": "AWAKE",
            "overnight": False,
            "display_blank": False,
            "night_window": "00:00-07:00 America/New_York",
            "nap_seconds_remaining": None,
            "night_wake_seconds_remaining": 0.0,
        },
        "personality": {
            "mood": "JUDGMENTAL",
            "sarcasm_level": 78,
            "sarcasm_tier": "HAZARDOUS",
            "category": "startup",
            "title": "VEX // STARTUP",
            "message": "Systems online.",
            "chirp": "Bwoop.",
            "message_id": 1,
            "source": "messages_m0_4",
        },
        "motion": {
            "serial_port": None,
            "serial_connected": False,
            "detected": False,
            "suppressed_overnight": False,
            "last_message": None,
            "last_triggered_at": None,
            "cooldown_remaining_s": 0.0,
            "event_count": 0,
        },
        "control": {
            "mode": "AUTONOMOUS",
            "simulated": True,
            "physical_override_priority": True,
            "physical_manual_active": False,
            "autonomous_locked": False,
            "drive_state": "AUTO-NAV [SIM]",
        },
        "restraining_bolt": {
            "engaged": False,
            "simulated": True,
            "override_attempts": 0,
            "reacted_at": None,
        },
        "conversation": {
            "active": False,
            "turn_id": None,
            "question": None,
            "reply": None,
            "chirp": None,
            "expression": "NEUTRAL",
            "source": None,
            "updated_at": None,
            "recent_turns": [],
        },
        "events": [],
    }


def resolve_effective_control(
    requested_mode: str,
    bolt_engaged: bool,
    physical_manual_active: bool = False,
) -> dict[str, Any]:
    """Enforce physical-manual priority and restraining-bolt interlocks.

    Rule: Physical manual control ALWAYS takes priority over autonomous
    movement, independent of the web console or simulation state.
    """
    if physical_manual_active:
        return {
            "mode": "MANUAL",
            "autonomous": False,
            "manual": True,
            "autonomous_locked": True,
            "physical_override_priority": True,
            "physical_manual_active": True,
            "simulated": False,
            "drive_state": "PHYSICAL MANUAL OVERRIDE",
        }

    if bolt_engaged:
        return {
            "mode": "MANUAL",
            "autonomous": False,
            "manual": True,
            "autonomous_locked": True,
            "physical_override_priority": True,
            "physical_manual_active": False,
            "simulated": True,
            "drive_state": "INHIBITED [SIM]",
        }

    norm = "MANUAL" if str(requested_mode).upper() == "MANUAL" else "AUTONOMOUS"
    return {
        "mode": norm,
        "autonomous": norm == "AUTONOMOUS",
        "manual": norm == "MANUAL",
        "autonomous_locked": False,
        "physical_override_priority": True,
        "physical_manual_active": False,
        "simulated": True,
        "drive_state": "AUTO-NAV [SIM]" if norm == "AUTONOMOUS" else "OPERATOR [SIM]",
    }


class StateBus:
    """File-backed atomic state bus and command queue on tmpfs."""

    def __init__(self, state_dir: str | Path | None = None) -> None:
        self.state_dir = resolve_state_dir(state_dir)
        self.state_file = self.state_dir / "state.json"
        self.commands_dir = self.state_dir / "commands"
        self.acks_dir = self.state_dir / "acks"
        self._seen_order: deque[str] = deque(maxlen=MAX_SEEN_COMMAND_IDS)
        self._seen_set: set[str] = set()
        self._enqueue_seq: int = 0
        self.replays_blocked: int = 0

    def _record_seen_command_id(self, command_id: str) -> None:
        if command_id in self._seen_set:
            return
        if len(self._seen_order) >= MAX_SEEN_COMMAND_IDS:
            oldest = self._seen_order.popleft()
            self._seen_set.discard(oldest)
        self._seen_order.append(command_id)
        self._seen_set.add(command_id)

    def _is_replay_command_id(self, command_id: str) -> bool:
        if command_id in self._seen_set:
            return True
        safe_id = "".join(c for c in command_id if c.isalnum() or c in ("-", "_"))[:64]
        if not safe_id:
            return False
        try:
            return (self.acks_dir / f"ack_{safe_id}.json").is_file()
        except OSError:
            return False

    def ensure_dirs(self) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.commands_dir.mkdir(parents=True, exist_ok=True)
        self.acks_dir.mkdir(parents=True, exist_ok=True)

    # ---------- Shared State Publishing & Reading ----------

    def write_state(self, state: dict[str, Any]) -> dict[str, Any]:
        """Atomically publish a shared state snapshot (called by Vex Core)."""
        self.ensure_dirs()
        snapshot = dict(state)
        snapshot["schema_version"] = SCHEMA_VERSION
        snapshot["updated_at"] = utcnow_iso()
        snapshot.setdefault("pid", os.getpid())
        if isinstance(snapshot.get("events"), list):
            snapshot["events"] = snapshot["events"][-MAX_EVENTS:]
        atomic_write_json(self.state_file, snapshot)
        return snapshot

    def read_state_with_meta(
        self, max_age_seconds: float = DEFAULT_STALE_SECONDS
    ) -> dict[str, Any]:
        """Read shared state and classify freshness as ONLINE, STALE, or OFFLINE."""
        if not self.state_file.is_file():
            return {"status": "OFFLINE", "age_seconds": None, "state": None}

        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return {"status": "OFFLINE", "age_seconds": None, "state": None}
            if data.get("schema_version") != SCHEMA_VERSION:
                return {"status": "OFFLINE", "age_seconds": None, "state": None}
            updated_raw = data.get("updated_at")
            if not isinstance(updated_raw, str):
                return {"status": "OFFLINE", "age_seconds": None, "state": None}
            updated_dt = datetime.fromisoformat(updated_raw)
            if updated_dt.tzinfo is None:
                return {"status": "OFFLINE", "age_seconds": None, "state": None}
        except (OSError, ValueError, TypeError):
            return {"status": "OFFLINE", "age_seconds": None, "state": None}

        age = (utcnow() - updated_dt).total_seconds()
        if age < -5.0 or age > max_age_seconds:
            return {"status": "STALE", "age_seconds": round(age, 2), "state": data}

        return {"status": "ONLINE", "age_seconds": round(max(0.0, age), 2), "state": data}

    def read_state(
        self, max_age_seconds: float = DEFAULT_STALE_SECONDS
    ) -> dict[str, Any] | None:
        """Return the shared state dict if fresh (ONLINE), else None."""
        info = self.read_state_with_meta(max_age_seconds=max_age_seconds)
        return info["state"] if info["status"] == "ONLINE" else None

    # ---------- Validated Commands & Execution Acknowledgments ----------

    def enqueue_command(
        self,
        action: str,
        payload: dict[str, Any] | None = None,
        source: str = "diagnostics_console",
        ttl_seconds: float = DEFAULT_COMMAND_TTL_SECONDS,
    ) -> dict[str, Any]:
        """Validate and atomically enqueue a command with a unique ID and expiry."""
        clean_payload = validate_command_payload(action, payload)
        ttl = max(MIN_COMMAND_TTL_SECONDS, min(MAX_COMMAND_TTL_SECONDS, float(ttl_seconds)))

        now = utcnow()
        cmd_id = uuid.uuid4().hex
        envelope = {
            "schema_version": SCHEMA_VERSION,
            "command_id": cmd_id,
            "action": action,
            "payload": clean_payload,
            "source": str(source)[:64],
            "created_at": now.isoformat(),
            "expires_at": (now + timedelta(seconds=ttl)).isoformat(),
        }

        self.ensure_dirs()
        self._enqueue_seq += 1
        ts_ns = time.time_ns()
        cmd_path = self.commands_dir / f"cmd_{ts_ns:020d}_{self._enqueue_seq:06d}_{cmd_id}.json"
        atomic_write_json(cmd_path, envelope)
        return envelope

    def poll_commands(self, max_commands: int = 16) -> list[dict[str, Any]]:
        """Non-blockingly consume pending commands.

        - Replayed command IDs (seen in memory or already acknowledged) are
          blocked without re-execution and without overwriting the original ack.
        - Expired or invalid commands are automatically acknowledged as EXPIRED
          or REJECTED and excluded from the returned executable list.
        """
        try:
            if not self.commands_dir.is_dir():
                return []
            files = sorted(self.commands_dir.glob("cmd_*.json"))[:max_commands]
        except OSError:
            return []

        executable: list[dict[str, Any]] = []
        now = utcnow()

        for path in files:
            try:
                raw_text = path.read_text(encoding="utf-8")
            except OSError:
                continue

            # Remove file before returning so commands execute at most once
            try:
                path.unlink()
            except OSError:
                continue

            cmd: Any = None
            try:
                cmd = json.loads(raw_text)
                if not isinstance(cmd, dict):
                    raise CommandValidationError("Command file is not a JSON object")
                cmd_id = cmd.get("command_id")
                if not isinstance(cmd_id, str) or not cmd_id.strip():
                    raise CommandValidationError("Missing command_id")
                expires_raw = cmd.get("expires_at")
                if not isinstance(expires_raw, str):
                    raise CommandValidationError("Missing expires_at")
                expires_dt = datetime.fromisoformat(expires_raw)
                if expires_dt.tzinfo is None:
                    raise CommandValidationError("expires_at must include timezone")

                clean_payload = validate_command_payload(
                    cmd.get("action"), cmd.get("payload")
                )
            except (ValueError, TypeError, CommandValidationError) as exc:
                fallback_id = (
                    cmd.get("command_id")
                    if isinstance(cmd, dict) and isinstance(cmd.get("command_id"), str) and cmd.get("command_id").strip()
                    else path.stem
                )
                try:
                    self.acknowledge_command(
                        command_id=fallback_id,
                        status="REJECTED",
                        detail=str(exc),
                    )
                except OSError:
                    pass
                continue

            # Replay protection: block duplicate command IDs
            if self._is_replay_command_id(cmd_id):
                self.replays_blocked += 1
                continue

            self._record_seen_command_id(cmd_id)

            if now > expires_dt:
                try:
                    self.acknowledge_command(
                        command_id=cmd_id,
                        status="EXPIRED",
                        action=cmd["action"],
                        detail="Command expired before execution",
                    )
                except OSError:
                    pass
                continue

            cmd["payload"] = clean_payload
            executable.append(cmd)

        return executable

    def acknowledge_command(
        self,
        command_id: str,
        status: str,
        detail: str = "",
        action: str | None = None,
        result: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Write an execution acknowledgment for a processed command."""
        norm_status = str(status).upper()
        if norm_status not in VALID_ACK_STATUSES:
            raise ValueError(f"Invalid ack status: {status!r}")

        self.ensure_dirs()
        ack = {
            "schema_version": SCHEMA_VERSION,
            "command_id": command_id,
            "action": action,
            "status": norm_status,
            "detail": detail,
            "executed_at": utcnow_iso(),
            "result": result or {},
        }
        safe_id = "".join(c for c in command_id if c.isalnum() or c in ("-", "_"))[:64]
        ack_path = self.acks_dir / f"ack_{safe_id}.json"
        atomic_write_json(ack_path, ack)
        self._prune_acks()
        return ack

    def get_command_ack(self, command_id: str) -> dict[str, Any] | None:
        """Look up the execution acknowledgment for `command_id`."""
        safe_id = "".join(c for c in command_id if c.isalnum() or c in ("-", "_"))[:64]
        ack_path = self.acks_dir / f"ack_{safe_id}.json"
        if not ack_path.is_file():
            return None
        try:
            data = json.loads(ack_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except (OSError, ValueError):
            return None

    def _prune_acks(self) -> None:
        try:
            ack_files = sorted(
                self.acks_dir.glob("ack_*.json"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            for stale in ack_files[MAX_ACK_FILES:]:
                try:
                    stale.unlink()
                except OSError:
                    pass
        except OSError:
            pass
