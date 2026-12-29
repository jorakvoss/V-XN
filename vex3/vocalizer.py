"""Restricted, asynchronous speech vocalizer adapter for VEX 3.1.

Completely independent of the read-only Home Assistant monitoring pipeline
(`vex2/ha_monitor/monitor.py`, `vex2/ha_awareness.py`, `vex3/ha_reader.py`).

Security & Reliability Architecture:
- Preferred transport (`ha_webhook`): calls a single Home Assistant local-only
  webhook (`POST {ha_url}/api/webhook/{webhook_id}`) where Home Assistant itself
  hard-codes the fixed `assist_satellite.announce` action, fixed satellite
  entity target, `preannounce: false`, `local_only: true`, and shared-secret
  verification. No unrestricted HA API token lives on the Raspberry Pi.
- Optional fallback transport (`ha_service`): calls ONLY
  `POST {ha_url}/api/services/assist_satellite/announce` with `preannounce: false`
  and a single startup-validated `assist_satellite.*` entity ID using a separate
  dedicated token outside the repository.
- External config & credentials: loaded exclusively from `~/.config/vex/`
  (or `VEX_VOCALIZER_CONFIG` / env vars) — never stored in git.
- Asynchronous bounded worker queue (`maxsize=3`), unique `request_id`s,
  expiration timestamps, cooldown + per-minute rate limiting, and zero-retry
  duplicate suppression after ambiguous HTTP timeouts.
- Honest status reporting: HTTP 2xx reports `ACCEPTED_BY_HA` with
  `playback_confirmed: False` (never falsely claiming verified speaker playback).
- Respects simulation mode, overnight standby (never queues overnight speech),
  and intentional speech toggles; failures never block text responses or Vex Core.
"""

from __future__ import annotations

import hashlib
import json
import os
import queue
import re
import socket
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse


DEFAULT_CONFIG_PATH = Path.home() / ".config" / "vex" / "vocalizer.json"
DEFAULT_SECRET_PATH = Path.home() / ".config" / "vex" / "ha_vocalizer_secret"
DEFAULT_TOKEN_PATH = Path.home() / ".config" / "vex" / "ha_vocalizer_token"

VALID_TRANSPORTS = frozenset({"ha_webhook", "ha_service"})
SATELLITE_ENTITY_RE = re.compile(r"^assist_satellite\.[a-z0-9_]+$")
WEBHOOK_ID_RE = re.compile(r"^[A-Za-z0-9_-]{12,128}$")
_CTRL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")

DEFAULT_QUEUE_MAXSIZE = 3
DEFAULT_TTL_SECONDS = 10.0
DEFAULT_TIMEOUT_SECONDS = 4.0
DEFAULT_MIN_INTERVAL_SECONDS = 4.0
DEFAULT_AMBIGUOUS_COOLDOWN_SECONDS = 10.0
DEFAULT_DEDUPE_WINDOW_SECONDS = 15.0
DEFAULT_MAX_PER_MINUTE = 8
DEFAULT_MAX_CHARS = 260
MAX_HISTORY_RECORDS = 50

# Injectable HTTP sender signature: (url, headers, body_bytes, timeout_s) -> (status_code, body_text)
HttpSender = Callable[[str, dict[str, str], bytes, float], tuple[int, str]]


class VocalizerConfigError(ValueError):
    """Raised when local vocalizer configuration fails strict validation."""


@dataclass(frozen=True)
class VocalizerConfig:
    enabled: bool = False
    transport: str = "ha_webhook"  # Preferred: HA-side restricted webhook
    ha_url: str = ""
    webhook_id: str = ""
    satellite_entity_id: str = ""
    preannounce: bool = False
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    min_interval_seconds: float = DEFAULT_MIN_INTERVAL_SECONDS
    ambiguous_cooldown_seconds: float = DEFAULT_AMBIGUOUS_COOLDOWN_SECONDS
    dedupe_window_seconds: float = DEFAULT_DEDUPE_WINDOW_SECONDS
    max_per_minute: int = DEFAULT_MAX_PER_MINUTE
    max_chars: int = DEFAULT_MAX_CHARS
    ttl_seconds: float = DEFAULT_TTL_SECONDS
    respect_overnight_standby: bool = True
    secret_file: str = str(DEFAULT_SECRET_PATH)
    token_file: str = str(DEFAULT_TOKEN_PATH)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _read_secret_file(path_str: str) -> str:
    if not path_str:
        return ""
    try:
        p = Path(path_str).expanduser()
        if p.is_file():
            return p.read_text(encoding="utf-8").strip()
    except OSError:
        pass
    return ""


def _parse_bool_env(name: str, default: bool | None = None) -> bool | None:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off")


def validate_vocalizer_config(cfg: VocalizerConfig) -> tuple[bool, str]:
    """Validate configuration strictly without exposing secret values."""
    if not cfg.enabled:
        return False, "Vocalizer disabled in configuration"

    if cfg.transport not in VALID_TRANSPORTS:
        return False, f"Unsupported vocalizer transport: {cfg.transport!r}"

    parsed = urlparse(cfg.ha_url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return False, "Invalid or missing ha_url (must be http:// or https://)"

    if cfg.transport == "ha_webhook":
        if not WEBHOOK_ID_RE.match(cfg.webhook_id.strip()):
            return False, "Invalid or missing webhook_id (expected 12-128 alphanumeric/_/- chars)"
    else:
        if not SATELLITE_ENTITY_RE.match(cfg.satellite_entity_id.strip()):
            return (
                False,
                "Invalid satellite_entity_id (must match assist_satellite.<name>)",
            )

    if cfg.preannounce is not False:
        return False, "preannounce must be false for VEX vocalizer playback"

    return True, "Configuration valid"


def load_vocalizer_config(
    config_path: str | Path | None = None,
) -> tuple[VocalizerConfig, str | None]:
    """Load local vocalizer config from outside the repo.

    Returns `(config, error_reason)`. Missing config cleanly returns a disabled
    config so the console runs normally without speech.
    """
    env_enable = _parse_bool_env("VEX_ENABLE_SPEECH", default=None)
    if env_enable is False:
        return VocalizerConfig(enabled=False), "Disabled by VEX_ENABLE_SPEECH=false"

    if config_path is not None:
        path = Path(config_path).expanduser()
    else:
        env_path = os.environ.get("VEX_VOCALIZER_CONFIG", "").strip()
        path = Path(env_path).expanduser() if env_path else DEFAULT_CONFIG_PATH

    if not path.is_file():
        return VocalizerConfig(enabled=False), "Local vocalizer config not found"

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return VocalizerConfig(enabled=False), "Vocalizer config must be a JSON object"
    except (OSError, ValueError) as exc:
        return VocalizerConfig(enabled=False), f"Failed to read vocalizer config: {exc}"

    enabled_flag = bool(raw.get("enabled", False))
    if env_enable is not None:
        enabled_flag = enabled_flag and env_enable

    try:
        cfg = VocalizerConfig(
            enabled=enabled_flag,
            transport=str(raw.get("transport", "ha_webhook")).strip(),
            ha_url=str(raw.get("ha_url", "")).strip().rstrip("/"),
            webhook_id=str(raw.get("webhook_id", "")).strip(),
            satellite_entity_id=str(raw.get("satellite_entity_id", "")).strip(),
            preannounce=bool(raw.get("preannounce", False)),
            timeout_seconds=max(1.0, min(10.0, float(raw.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS)))),
            min_interval_seconds=max(1.0, min(60.0, float(raw.get("min_interval_seconds", DEFAULT_MIN_INTERVAL_SECONDS)))),
            ambiguous_cooldown_seconds=max(
                2.0, min(60.0, float(raw.get("ambiguous_cooldown_seconds", DEFAULT_AMBIGUOUS_COOLDOWN_SECONDS)))
            ),
            dedupe_window_seconds=max(
                2.0, min(120.0, float(raw.get("dedupe_window_seconds", DEFAULT_DEDUPE_WINDOW_SECONDS)))
            ),
            max_per_minute=max(1, min(30, int(raw.get("max_per_minute", DEFAULT_MAX_PER_MINUTE)))),
            max_chars=max(40, min(400, int(raw.get("max_chars", DEFAULT_MAX_CHARS)))),
            ttl_seconds=max(2.0, min(30.0, float(raw.get("ttl_seconds", DEFAULT_TTL_SECONDS)))),
            respect_overnight_standby=bool(raw.get("respect_overnight_standby", True)),
            secret_file=str(raw.get("secret_file", str(DEFAULT_SECRET_PATH))),
            token_file=str(raw.get("token_file", str(DEFAULT_TOKEN_PATH))),
        )
    except (TypeError, ValueError) as exc:
        return VocalizerConfig(enabled=False), f"Invalid vocalizer config values: {exc}"

    if not cfg.enabled:
        return cfg, "Vocalizer disabled in config"

    valid, reason = validate_vocalizer_config(cfg)
    if not valid:
        return VocalizerConfig(enabled=False), reason

    return cfg, None


def _default_http_sender(
    url: str, headers: dict[str, str], body: bytes, timeout_s: float
) -> tuple[int, str]:
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            return int(resp.status), resp.read(512).decode("utf-8", errors="replace")
    except urllib.error.HTTPError as err:
        detail = ""
        try:
            detail = err.read(256).decode("utf-8", errors="replace")
        except OSError:
            pass
        return int(err.code), detail


class RestrictedVocalizer:
    """Asynchronous, rate-limited, duplicate-safe speech playback adapter."""

    def __init__(
        self,
        *,
        config: VocalizerConfig | None = None,
        config_path: str | Path | None = None,
        secret: str | None = None,
        token: str | None = None,
        http_sender: HttpSender | None = None,
        queue_maxsize: int = DEFAULT_QUEUE_MAXSIZE,
        clock: Callable[[], float] | None = None,
        now_utc: Callable[[], datetime] | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._clock = clock or time.monotonic
        self._now_utc = now_utc or _utcnow
        self._http_sender: HttpSender = http_sender or _default_http_sender
        self._queue_maxsize = max(1, int(queue_maxsize))

        if config is not None:
            valid, reason = validate_vocalizer_config(config)
            if config.enabled and not valid:
                self.config = VocalizerConfig(enabled=False)
                self._config_error: str | None = reason
            else:
                self.config = config
                self._config_error = None if config.enabled else reason
        else:
            self.config, self._config_error = load_vocalizer_config(config_path)

        # Resolve credential outside repo (never logged or returned in status)
        self._secret = (
            secret
            if secret is not None
            else (os.environ.get("VEX_VOCALIZER_SECRET", "").strip() or _read_secret_file(self.config.secret_file))
        )
        self._token = (
            token
            if token is not None
            else (os.environ.get("VEX_VOCALIZER_TOKEN", "").strip() or _read_secret_file(self.config.token_file))
        )

        # For ha_service transport, require dedicated token before enabling
        if self.config.enabled and self.config.transport == "ha_service" and not self._token:
            self.config = VocalizerConfig(enabled=False)
            self._config_error = "Missing dedicated HA vocalizer token for ha_service transport"

        self._queue: queue.Queue[dict[str, Any] | None] = queue.Queue(maxsize=self._queue_maxsize)
        self._stop_event = threading.Event()
        self._worker: threading.Thread | None = None

        # Rate-limit, cooldown, dedupe & history state (RAM-only)
        self._recent_dispatches: deque[float] = deque()
        self._next_allowed_at: float = 0.0
        self._seen_request_ids: deque[str] = deque(maxlen=128)
        self._seen_request_set: set[str] = set()
        self._recent_hashes: dict[str, float] = {}
        self._records: dict[str, dict[str, Any]] = {}
        self._record_order: deque[str] = deque(maxlen=MAX_HISTORY_RECORDS)
        self._last_status: str = "READY" if self.config.enabled else "DISABLED"
        self._last_error: str | None = self._config_error
        self._last_request_id: str | None = None

        if self.config.enabled:
            self._worker = threading.Thread(
                target=self._worker_loop,
                name="vex-vocalizer-worker",
                daemon=True,
            )
            self._worker.start()

    @property
    def enabled(self) -> bool:
        return bool(self.config.enabled)

    def shutdown(self, timeout_s: float = 2.0) -> None:
        """Stop the background worker cleanly without leaking threads."""
        self._stop_event.set()
        if self._worker is not None and self._worker.is_alive():
            try:
                self._queue.put_nowait(None)
            except queue.Full:
                pass
            self._worker.join(timeout=timeout_s)

    def _sanitize_message(self, message: str) -> str:
        clean = _CTRL_CHARS_RE.sub(" ", str(message))
        clean = " ".join(clean.split()).strip()
        if len(clean) > self.config.max_chars:
            cut = clean[: self.config.max_chars - 1].rsplit(" ", 1)[0].rstrip(",;:-")
            clean = (cut or clean[: self.config.max_chars - 1]) + "."
        return clean

    def _message_hash(self, message: str) -> str:
        return hashlib.sha256(message.lower().encode("utf-8")).hexdigest()[:16]

    def _store_record_locked(self, record: dict[str, Any]) -> dict[str, Any]:
        req_id = record["request_id"]
        if req_id not in self._records:
            if len(self._record_order) >= MAX_HISTORY_RECORDS:
                oldest = self._record_order.popleft()
                self._records.pop(oldest, None)
            self._record_order.append(req_id)
        self._records[req_id] = dict(record)
        self._last_status = record["status"]
        self._last_request_id = req_id
        if record["status"] in ("UNAVAILABLE", "TIMEOUT_AMBIGUOUS"):
            self._last_error = record.get("detail")
        elif record["status"] == "ACCEPTED_BY_HA":
            self._last_error = None
        return dict(record)

    def _prune_rate_and_dedupe_locked(self, now_mono: float) -> None:
        cutoff_min = now_mono - 60.0
        while self._recent_dispatches and self._recent_dispatches[0] < cutoff_min:
            self._recent_dispatches.popleft()

        expired_hashes = [
            h for h, expires in self._recent_hashes.items() if now_mono >= expires
        ]
        for h in expired_hashes:
            del self._recent_hashes[h]

    def submit(
        self,
        message: str,
        *,
        request_id: str | None = None,
        speak_requested: bool = True,
        simulated: bool = False,
        overnight_standby: bool = False,
        source: str = "console_text",
        ttl_seconds: float | None = None,
    ) -> dict[str, Any]:
        """Validate policy & enqueue an asynchronous speech request.

        Never blocks on network I/O and never raises on unavailable services.
        """
        req_id = (request_id or f"spk_{uuid.uuid4().hex[:16]}").strip()
        clean_msg = self._sanitize_message(message)
        now_utc = self._now_utc()
        now_mono = self._clock()
        ttl = self.config.ttl_seconds if ttl_seconds is None else max(0.5, min(30.0, float(ttl_seconds)))
        expires_at = (now_utc + timedelta(seconds=ttl)).isoformat()

        def _reject(status: str, detail: str) -> dict[str, Any]:
            rec = {
                "request_id": req_id,
                "status": status,
                "playback_confirmed": False,
                "detail": detail,
                "transport": self.config.transport,
                "created_at": now_utc.isoformat(),
                "expires_at": expires_at,
                "completed_at": now_utc.isoformat(),
            }
            with self._lock:
                return self._store_record_locked(rec)

        # 1. Policy gates (evaluated strictly before touching any queue or network)
        if simulated:
            return _reject("SKIPPED_SIMULATION", "Speech playback disabled in simulation mode")
        if overnight_standby and self.config.respect_overnight_standby:
            return _reject("SUPPRESSED_OVERNIGHT", "Muted during overnight standby; not queued for later")
        if source == "voice_assist":
            return _reject("VOICE_PIPELINE_HANDLES_TTS", "Voice assistant pipeline speaks directly")
        if not speak_requested:
            return _reject("USER_MUTED", "Operator speech toggle is off")
        if not self.config.enabled:
            return _reject("DISABLED", self._config_error or "Vocalizer is disabled")
        if not clean_msg:
            return _reject("REJECTED", "Speech message is empty")

        msg_hash = self._message_hash(clean_msg)

        with self._lock:
            self._prune_rate_and_dedupe_locked(now_mono)

            # 2. Request ID & recent-content duplicate suppression (prevents double-play!)
            if req_id in self._seen_request_set:
                return self._store_record_locked(
                    {
                        "request_id": req_id,
                        "status": "DUPLICATE_SUPPRESSED",
                        "playback_confirmed": False,
                        "detail": "Duplicate request_id suppressed",
                        "transport": self.config.transport,
                        "created_at": now_utc.isoformat(),
                        "expires_at": expires_at,
                        "completed_at": now_utc.isoformat(),
                    }
                )
            if msg_hash in self._recent_hashes:
                return self._store_record_locked(
                    {
                        "request_id": req_id,
                        "status": "DUPLICATE_SUPPRESSED",
                        "playback_confirmed": False,
                        "detail": "Identical utterance recently dispatched; duplicate suppressed",
                        "transport": self.config.transport,
                        "created_at": now_utc.isoformat(),
                        "expires_at": expires_at,
                        "completed_at": now_utc.isoformat(),
                    }
                )

            # 3. Cooldown & per-minute rate limiting
            if now_mono < self._next_allowed_at:
                wait_s = round(self._next_allowed_at - now_mono, 1)
                return self._store_record_locked(
                    {
                        "request_id": req_id,
                        "status": "RATE_LIMITED",
                        "playback_confirmed": False,
                        "detail": f"Cooldown active ({wait_s}s remaining)",
                        "transport": self.config.transport,
                        "created_at": now_utc.isoformat(),
                        "expires_at": expires_at,
                        "completed_at": now_utc.isoformat(),
                    }
                )

            if len(self._recent_dispatches) >= self.config.max_per_minute:
                return self._store_record_locked(
                    {
                        "request_id": req_id,
                        "status": "RATE_LIMITED",
                        "playback_confirmed": False,
                        "detail": f"Rate limit reached ({self.config.max_per_minute}/min)",
                        "transport": self.config.transport,
                        "created_at": now_utc.isoformat(),
                        "expires_at": expires_at,
                        "completed_at": now_utc.isoformat(),
                    }
                )

            # Reserve dedupe + rate-limit slot immediately to prevent concurrent burst races
            if len(self._seen_request_ids) >= 128:
                oldest_id = self._seen_request_ids.popleft()
                self._seen_request_set.discard(oldest_id)
            self._seen_request_ids.append(req_id)
            self._seen_request_set.add(req_id)

            item = {
                "request_id": req_id,
                "message": clean_msg,
                "msg_hash": msg_hash,
                "created_at": now_utc.isoformat(),
                "expires_at": expires_at,
                "expires_dt": now_utc + timedelta(seconds=ttl),
            }

            try:
                self._queue.put_nowait(item)
            except queue.Full:
                return self._store_record_locked(
                    {
                        "request_id": req_id,
                        "status": "QUEUE_FULL",
                        "playback_confirmed": False,
                        "detail": "Vocalizer queue is full; speech request dropped",
                        "transport": self.config.transport,
                        "created_at": now_utc.isoformat(),
                        "expires_at": expires_at,
                        "completed_at": now_utc.isoformat(),
                    }
                )

            self._recent_dispatches.append(now_mono)
            self._next_allowed_at = now_mono + self.config.min_interval_seconds
            self._recent_hashes[msg_hash] = now_mono + self.config.dedupe_window_seconds

            return self._store_record_locked(
                {
                    "request_id": req_id,
                    "status": "QUEUED",
                    "playback_confirmed": False,
                    "detail": "Queued for restricted Home Assistant speech dispatch",
                    "transport": self.config.transport,
                    "created_at": now_utc.isoformat(),
                    "expires_at": expires_at,
                    "completed_at": None,
                }
            )

    def _build_request(self, item: dict[str, Any]) -> tuple[str, dict[str, str], bytes]:
        """Build the strictly narrow HTTP payload for the configured transport."""
        headers = {"Content-Type": "application/json"}
        if self.config.transport == "ha_webhook":
            # HA automation enforces fixed assist_satellite.announce + fixed entity + preannounce:false
            url = f"{self.config.ha_url}/api/webhook/{self.config.webhook_id}"
            payload: dict[str, Any] = {
                "message": item["message"],
                "request_id": item["request_id"],
            }
            if self._secret:
                payload["secret"] = self._secret
            return url, headers, json.dumps(payload).encode("utf-8")

        # Fallback ha_service: strictly locked to assist_satellite/announce + preannounce:false
        url = f"{self.config.ha_url}/api/services/assist_satellite/announce"
        headers["Authorization"] = f"Bearer {self._token}"
        payload = {
            "entity_id": self.config.satellite_entity_id,
            "message": item["message"],
            "preannounce": False,
        }
        return url, headers, json.dumps(payload).encode("utf-8")

    def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                item = self._queue.get(timeout=0.2)
            except queue.Empty:
                continue

            if item is None:
                self._queue.task_done()
                break

            try:
                self._process_item(item)
            finally:
                self._queue.task_done()

    def _process_item(self, item: dict[str, Any]) -> None:
        req_id = item["request_id"]
        now_utc = self._now_utc()

        # Check expiration before dispatching (never speak stale queued utterances)
        if now_utc > item["expires_dt"]:
            with self._lock:
                self._store_record_locked(
                    {
                        "request_id": req_id,
                        "status": "EXPIRED",
                        "playback_confirmed": False,
                        "detail": "Speech request expired before dispatch",
                        "transport": self.config.transport,
                        "created_at": item["created_at"],
                        "expires_at": item["expires_at"],
                        "completed_at": now_utc.isoformat(),
                    }
                )
            return

        with self._lock:
            self._store_record_locked(
                {
                    "request_id": req_id,
                    "status": "DISPATCHING",
                    "playback_confirmed": False,
                    "detail": "Sending request to Home Assistant vocalizer interface",
                    "transport": self.config.transport,
                    "created_at": item["created_at"],
                    "expires_at": item["expires_at"],
                    "completed_at": None,
                }
            )

        url, headers, body = self._build_request(item)
        status: str
        detail: str
        http_code: int | None = None

        try:
            http_code, _resp_body = self._http_sender(
                url, headers, body, self.config.timeout_seconds
            )
            if 200 <= http_code < 300:
                # Honest reporting: HA accepted the HTTP call, NOT confirmed speaker playback!
                status = "ACCEPTED_BY_HA"
                detail = f"Accepted by Home Assistant (HTTP {http_code}); playback completion not independently verified"
            else:
                status = "UNAVAILABLE"
                detail = f"Home Assistant vocalizer returned HTTP {http_code}"
        except (TimeoutError, socket.timeout):
            # Ambiguous timeout: HA may already be speaking. NEVER auto-retry!
            status = "TIMEOUT_AMBIGUOUS"
            detail = (
                f"Timed out after {self.config.timeout_seconds:.1f}s; "
                "not retried to prevent duplicate speech playback"
            )
            now_mono = self._clock()
            with self._lock:
                self._next_allowed_at = max(
                    self._next_allowed_at,
                    now_mono + self.config.ambiguous_cooldown_seconds,
                )
                self._recent_hashes[item["msg_hash"]] = max(
                    self._recent_hashes.get(item["msg_hash"], 0.0),
                    now_mono + max(self.config.dedupe_window_seconds, self.config.ambiguous_cooldown_seconds),
                )
        except (urllib.error.URLError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            if isinstance(reason, (TimeoutError, socket.timeout)):
                status = "TIMEOUT_AMBIGUOUS"
                detail = (
                    f"Timed out after {self.config.timeout_seconds:.1f}s; "
                    "not retried to prevent duplicate speech playback"
                )
                now_mono = self._clock()
                with self._lock:
                    self._next_allowed_at = max(
                        self._next_allowed_at,
                        now_mono + self.config.ambiguous_cooldown_seconds,
                    )
                    self._recent_hashes[item["msg_hash"]] = max(
                        self._recent_hashes.get(item["msg_hash"], 0.0),
                        now_mono + max(self.config.dedupe_window_seconds, self.config.ambiguous_cooldown_seconds),
                    )
            else:
                status = "UNAVAILABLE"
                detail = f"Speech endpoint unreachable: {reason}"

        with self._lock:
            self._store_record_locked(
                {
                    "request_id": req_id,
                    "status": status,
                    "playback_confirmed": False,
                    "http_status": http_code,
                    "detail": detail,
                    "transport": self.config.transport,
                    "created_at": item["created_at"],
                    "expires_at": item["expires_at"],
                    "completed_at": self._now_utc().isoformat(),
                }
            )

    def get_request_status(self, request_id: str) -> dict[str, Any] | None:
        with self._lock:
            rec = self._records.get(request_id)
            return dict(rec) if rec is not None else None

    def get_status(self, *, simulated: bool = False, overnight_standby: bool = False) -> dict[str, Any]:
        """Return safe status summary (never exposes tokens, secrets, webhook IDs, or URLs)."""
        with self._lock:
            now_mono = self._clock()
            self._prune_rate_and_dedupe_locked(now_mono)
            cooldown_rem = round(max(0.0, self._next_allowed_at - now_mono), 1)
            q_depth = self._queue.qsize()

            if not self.config.enabled:
                state = "DISABLED"
            elif simulated:
                state = "SIMULATED_MUTED"
            elif overnight_standby and self.config.respect_overnight_standby:
                state = "OVERNIGHT_MUTED"
            elif self._last_status in ("UNAVAILABLE", "TIMEOUT_AMBIGUOUS"):
                state = self._last_status
            else:
                state = "READY"

            return {
                "enabled": self.config.enabled,
                "default_speak_on": self.config.enabled,
                "state": state,
                "transport": self.config.transport if self.config.enabled else "none",
                "queue_depth": q_depth,
                "queue_capacity": self._queue_maxsize,
                "cooldown_remaining_s": cooldown_rem,
                "dispatches_last_minute": len(self._recent_dispatches),
                "max_per_minute": self.config.max_per_minute,
                "last_request_id": self._last_request_id,
                "last_request_status": self._last_status,
                "last_error": self._last_error,
            }
