"""Authenticated, narrow, opt-in Voice Ingress Listener for VEX 3.2 (Phase 6A).

Keeps the main Flask Diagnostics Console strictly bound to `127.0.0.1:5000`
while optionally exposing a minimal, single-purpose HTTP/HTTPS endpoint for
Home Assistant's dedicated `vex_conversation` Assist pipeline.

Security & Reliability Guarantees:
- Disabled by default: binds ZERO sockets unless `~/.config/vex/voice_ingress.json`
  (or `VEX_VOICE_INGRESS_CONFIG`) explicitly sets `"enabled": true` and passes
  strict validation.
- Dedicated credentials: reads ONLY `VEX_VOICE_TOKEN` or `~/.config/vex/ha_voice_token`
  (`chmod 600`), completely separate from HA monitoring, vocalizer, and console
  command credentials. Validated via `hmac.compare_digest`.
- Strict source-IP allowlisting: rejects non-allowlisted clients with HTTP 403
  before reading request bodies. Wildcard CIDRs (`0.0.0.0/0`, `::/0`) are forbidden.
- TLS with zero automatic downgrade: `tls_enabled` defaults to `true` (TLS 1.2+);
  if TLS configuration or certificate loading fails, startup fails closed with
  state `TLS_ERROR` and NEVER falls back to plaintext HTTP.
- Minimal surface area: exposes ONLY `POST /api/voice/ask` and
  `GET /api/voice/health`. Never exposes telemetry snapshots, drive/bolt commands,
  mode switching, vocalizer controls, configuration, or private HA data.
- Bounded concurrency (`BoundedSemaphore`), per-socket timeouts, 4 KB body cap,
  strict JSON schema (rejects unknown keys), auth-failure throttling, and clean
  graceful shutdown that never disrupts Vex Core or the localhost diagnostics HUD.
"""

from __future__ import annotations

import hmac
import ipaddress
import json
import os
import re
import socket
import ssl
import threading
import time
from collections import deque
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from vex3.conversation import ConversationValidationError


DEFAULT_VOICE_CONFIG_PATH = Path.home() / ".config" / "vex" / "voice_ingress.json"
DEFAULT_VOICE_TOKEN_PATH = Path.home() / ".config" / "vex" / "ha_voice_token"
DEFAULT_TLS_CERT_PATH = Path.home() / ".config" / "vex" / "tls" / "vex-voice.crt"
DEFAULT_TLS_KEY_PATH = Path.home() / ".config" / "vex" / "tls" / "vex-voice.key"

DEFAULT_VOICE_PORT = 5001
DEFAULT_MAX_BODY_BYTES = 4096
DEFAULT_MAX_CONCURRENT = 4
DEFAULT_SOCKET_TIMEOUT_SECONDS = 5.0
DEFAULT_AUTH_FAIL_LIMIT_PER_MIN = 10
MIN_TOKEN_LENGTH = 16

ALLOWED_ASK_FIELDS = frozenset({"question", "request_id", "device_label", "language"})
_SAFE_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_:-]{1,64}$")
_SAFE_LANGUAGE_RE = re.compile(r"^[A-Za-z0-9_-]{2,16}$")

# Callback signature matching VexConsoleEngine.handle_voice_ask(...)
VoiceAskHandler = Callable[..., tuple[int, dict[str, Any]]]
PolicyStateProvider = Callable[[], str]


@dataclass(frozen=True)
class VoiceIngressConfig:
    enabled: bool = False
    bind_host: str = "127.0.0.1"
    port: int = DEFAULT_VOICE_PORT
    allowed_ips: tuple[str, ...] = ()
    token_file: str = str(DEFAULT_VOICE_TOKEN_PATH)
    tls_enabled: bool = True
    tls_cert_file: str = str(DEFAULT_TLS_CERT_PATH)
    tls_key_file: str = str(DEFAULT_TLS_KEY_PATH)
    tls_ca_file: str = ""
    tls_require_client_cert: bool = False
    max_body_bytes: int = DEFAULT_MAX_BODY_BYTES
    max_concurrent: int = DEFAULT_MAX_CONCURRENT
    socket_timeout_seconds: float = DEFAULT_SOCKET_TIMEOUT_SECONDS
    auth_fail_limit_per_min: int = DEFAULT_AUTH_FAIL_LIMIT_PER_MIN


def _parse_bool_env(name: str, default: bool | None = None) -> bool | None:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off")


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


def normalize_ip_address(remote_addr: str | None) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """Parse remote IP address, unwrapping IPv4-mapped IPv6 addresses cleanly."""
    if not remote_addr:
        return None
    cleaned = remote_addr.strip()
    if cleaned.startswith("::ffff:"):
        cleaned = cleaned[7:]
    try:
        addr = ipaddress.ip_address(cleaned)
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
            return addr.ipv4_mapped
        return addr
    except ValueError:
        return None


def parse_allowed_networks(
    raw_entries: tuple[str, ...] | list[str],
) -> tuple[list[ipaddress.IPv4Network | ipaddress.IPv6Network], str | None]:
    """Validate and parse strict IP/CIDR allowlist entries (rejects wildcards)."""
    networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for entry in raw_entries:
        if not isinstance(entry, str) or not entry.strip():
            return [], "allowed_ips entries must be non-empty IP or CIDR strings"
        text = entry.strip()
        if text == "*":
            return [], "Wildcard '*' is forbidden in allowed_ips"
        try:
            net = ipaddress.ip_network(text, strict=False)
        except ValueError:
            return [], f"Invalid IP/CIDR entry in allowed_ips: {text!r}"
        if net.prefixlen == 0:
            return [], f"Wildcard network {text!r} is forbidden in allowed_ips"
        networks.append(net)
    return networks, None


def validate_voice_ingress_config(cfg: VoiceIngressConfig) -> tuple[bool, str]:
    """Validate VoiceIngressConfig strictly without leaking credentials."""
    if not cfg.enabled:
        return False, "Voice ingress disabled in configuration"

    if not isinstance(cfg.bind_host, str) or not cfg.bind_host.strip():
        return False, "bind_host must be a non-empty host or IP string"

    if not isinstance(cfg.port, int) or isinstance(cfg.port, bool) or not (0 <= cfg.port <= 65535):
        return False, "port must be an integer between 0 and 65535"

    if not cfg.allowed_ips:
        return False, "allowed_ips must list at least one explicit Home Assistant host IP or CIDR"

    _nets, ip_err = parse_allowed_networks(cfg.allowed_ips)
    if ip_err is not None:
        return False, ip_err

    if cfg.tls_enabled:
        cert_p = Path(cfg.tls_cert_file).expanduser() if cfg.tls_cert_file else None
        key_p = Path(cfg.tls_key_file).expanduser() if cfg.tls_key_file else None
        if cert_p is None or not cert_p.is_file():
            return False, "TLS enabled but tls_cert_file does not exist (refusing plaintext fallback)"
        if key_p is None or not key_p.is_file():
            return False, "TLS enabled but tls_key_file does not exist (refusing plaintext fallback)"
        if cfg.tls_require_client_cert:
            ca_p = Path(cfg.tls_ca_file).expanduser() if cfg.tls_ca_file else None
            if ca_p is None or not ca_p.is_file():
                return False, "tls_require_client_cert is true but tls_ca_file does not exist"

    return True, "Configuration valid"


def load_voice_ingress_config(
    config_path: str | Path | None = None,
) -> tuple[VoiceIngressConfig, str | None]:
    """Load external voice ingress config from outside the repository.

    Missing config cleanly returns a disabled config so the console runs strictly
    on localhost (127.0.0.1:5000) with zero additional listening ports.
    """
    env_enable = _parse_bool_env("VEX_ENABLE_VOICE_INGRESS", default=None)
    if env_enable is False:
        return VoiceIngressConfig(enabled=False), "Disabled by VEX_ENABLE_VOICE_INGRESS=false"

    if config_path is not None:
        path = Path(config_path).expanduser()
    else:
        env_path = os.environ.get("VEX_VOICE_INGRESS_CONFIG", "").strip()
        path = Path(env_path).expanduser() if env_path else DEFAULT_VOICE_CONFIG_PATH

    if not path.is_file():
        return VoiceIngressConfig(enabled=False), "Local voice ingress config not found"

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return VoiceIngressConfig(enabled=False), "Voice ingress config must be a JSON object"
    except (OSError, ValueError) as exc:
        return VoiceIngressConfig(enabled=False), f"Failed to read voice ingress config: {exc}"

    enabled_flag = bool(raw.get("enabled", False))
    if env_enable is not None:
        enabled_flag = enabled_flag and env_enable

    raw_ips = raw.get("allowed_ips", [])
    if not isinstance(raw_ips, list):
        return VoiceIngressConfig(enabled=False), "allowed_ips must be a JSON list of IP/CIDR strings"

    try:
        cfg = VoiceIngressConfig(
            enabled=enabled_flag,
            bind_host=str(raw.get("bind_host", "127.0.0.1")).strip(),
            port=int(raw.get("port", DEFAULT_VOICE_PORT)),
            allowed_ips=tuple(str(x).strip() for x in raw_ips if str(x).strip()),
            token_file=str(raw.get("token_file", str(DEFAULT_VOICE_TOKEN_PATH))),
            tls_enabled=bool(raw.get("tls_enabled", True)),
            tls_cert_file=str(raw.get("tls_cert_file", str(DEFAULT_TLS_CERT_PATH))),
            tls_key_file=str(raw.get("tls_key_file", str(DEFAULT_TLS_KEY_PATH))),
            tls_ca_file=str(raw.get("tls_ca_file", "")),
            tls_require_client_cert=bool(raw.get("tls_require_client_cert", False)),
            max_body_bytes=max(256, min(16384, int(raw.get("max_body_bytes", DEFAULT_MAX_BODY_BYTES)))),
            max_concurrent=max(1, min(8, int(raw.get("max_concurrent", DEFAULT_MAX_CONCURRENT)))),
            socket_timeout_seconds=max(
                1.0, min(15.0, float(raw.get("socket_timeout_seconds", DEFAULT_SOCKET_TIMEOUT_SECONDS)))
            ),
            auth_fail_limit_per_min=max(
                1, min(60, int(raw.get("auth_fail_limit_per_min", DEFAULT_AUTH_FAIL_LIMIT_PER_MIN)))
            ),
        )
    except (TypeError, ValueError) as exc:
        return VoiceIngressConfig(enabled=False), f"Invalid voice ingress config values: {exc}"

    if not cfg.enabled:
        return cfg, "Voice ingress disabled in config"

    valid, reason = validate_voice_ingress_config(cfg)
    if not valid:
        return VoiceIngressConfig(enabled=False, tls_enabled=cfg.tls_enabled), reason

    return cfg, None


def _extract_voice_token(headers: Any) -> str | None:
    direct = (headers.get("X-Vex-Voice-Token") or "").strip()
    if direct:
        return direct
    auth = (headers.get("Authorization") or "").strip()
    if auth.lower().startswith("bearer "):
        tok = auth[7:].strip()
        if tok:
            return tok
    return None


class _BoundedThreadingHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer that bounds concurrent connections & TLS handshakes off the accept loop."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_cls: type[BaseHTTPRequestHandler],
        *,
        socket_timeout: float,
        max_connections: int,
        ssl_context: ssl.SSLContext | None = None,
        on_reject: Callable[[], None] | None = None,
    ) -> None:
        self._socket_timeout = float(socket_timeout)
        self._conn_semaphore = threading.BoundedSemaphore(max(1, int(max_connections)))
        self._ssl_context = ssl_context
        self._on_reject = on_reject
        super().__init__(server_address, handler_cls)

    def get_request(self) -> tuple[socket.socket, Any]:
        conn, addr = super().get_request()
        conn.settimeout(self._socket_timeout)
        return conn, addr

    def process_request(self, request: Any, client_address: Any) -> None:
        # Enforce hard cap on total active sockets/TLS handshakes BEFORE spawning a thread.
        if not self._conn_semaphore.acquire(blocking=False):
            if self._on_reject is not None:
                self._on_reject()
            self.shutdown_request(request)
            return

        t = threading.Thread(
            target=self._bounded_worker,
            args=(request, client_address),
            daemon=True,
        )
        t.start()

    def _bounded_worker(self, request: Any, client_address: Any) -> None:
        active_conn = request
        try:
            active_conn.settimeout(self._socket_timeout)
            if self._ssl_context is not None:
                try:
                    # Perform TLS handshake inside the bounded worker thread with active timeout
                    # so a stalled TCP client can NEVER block the accept loop or exhaust threads.
                    active_conn = self._ssl_context.wrap_socket(
                        active_conn,
                        server_side=True,
                        do_handshake_on_connect=True,
                    )
                    active_conn.settimeout(self._socket_timeout)
                except (ssl.SSLError, TimeoutError, socket.timeout, OSError):
                    if self._on_reject is not None:
                        self._on_reject()
                    return
            self.finish_request(active_conn, client_address)
        except Exception:
            self.handle_error(active_conn, client_address)
        finally:
            self.shutdown_request(active_conn)
            self._conn_semaphore.release()


class VoiceIngressServer:
    """Opt-in, single-purpose, authenticated voice ingress HTTP/HTTPS listener."""

    def __init__(
        self,
        ask_handler: VoiceAskHandler,
        *,
        policy_state_provider: PolicyStateProvider | None = None,
        config: VoiceIngressConfig | None = None,
        config_path: str | Path | None = None,
        token: str | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._ask_handler = ask_handler
        self._policy_state_provider = policy_state_provider
        self._clock: Callable[[], float] = clock or time.monotonic
        self._lock = threading.Lock()

        self._server: _BoundedThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._bound_port: int | None = None
        self._state: str = "DISABLED"
        self._last_error: str | None = None

        if config is not None:
            valid, reason = validate_voice_ingress_config(config)
            if config.enabled and not valid:
                self.config = VoiceIngressConfig(enabled=False, tls_enabled=config.tls_enabled)
                self._state = "TLS_ERROR" if "TLS" in reason else "CONFIG_ERROR"
                self._last_error = reason
            else:
                self.config = config
                self._last_error = None if config.enabled else reason
        else:
            loaded_cfg, load_err = load_voice_ingress_config(config_path)
            self.config = loaded_cfg
            self._last_error = load_err
            if load_err and "TLS" in load_err:
                self._state = "TLS_ERROR"

        # Dedicated voice token (never reads ha_token, ha_vocalizer_secret, or command_token)
        self._token = (
            token
            if token is not None
            else (os.environ.get("VEX_VOICE_TOKEN", "").strip() or _read_secret_file(self.config.token_file))
        )

        self._allowed_networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
        if self.config.enabled:
            if len(self._token) < MIN_TOKEN_LENGTH:
                self.config = VoiceIngressConfig(enabled=False, tls_enabled=self.config.tls_enabled)
                self._state = "CONFIG_ERROR"
                self._last_error = (
                    f"Missing or too-short dedicated voice token (minimum {MIN_TOKEN_LENGTH} chars)"
                )
            else:
                nets, ip_err = parse_allowed_networks(self.config.allowed_ips)
                if ip_err is not None or not nets:
                    self.config = VoiceIngressConfig(enabled=False, tls_enabled=self.config.tls_enabled)
                    self._state = "CONFIG_ERROR"
                    self._last_error = ip_err or "Empty allowed_ips"
                else:
                    self._allowed_networks = nets

        self._concurrency = threading.BoundedSemaphore(self.config.max_concurrent)
        self._auth_failures: deque[float] = deque()
        self._requests_handled = 0
        self._requests_rejected = 0

    @property
    def enabled(self) -> bool:
        return bool(self.config.enabled)

    @property
    def bound_port(self) -> int | None:
        with self._lock:
            return self._bound_port

    def _is_ip_allowed(self, remote_addr: str | None) -> bool:
        addr = normalize_ip_address(remote_addr)
        if addr is None:
            return False
        for net in self._allowed_networks:
            if addr.version == net.version and addr in net:
                return True
        return False

    def _check_auth_throttle(self) -> bool:
        now = self._clock()
        cutoff = now - 60.0
        with self._lock:
            while self._auth_failures and self._auth_failures[0] < cutoff:
                self._auth_failures.popleft()
            return len(self._auth_failures) >= self.config.auth_fail_limit_per_min

    def _record_auth_failure(self) -> None:
        now = self._clock()
        with self._lock:
            self._auth_failures.append(now)
            self._requests_rejected += 1

    def _build_ssl_context(self) -> ssl.SSLContext:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        cert_p = Path(self.config.tls_cert_file).expanduser()
        key_p = Path(self.config.tls_key_file).expanduser()
        ctx.load_cert_chain(certfile=str(cert_p), keyfile=str(key_p))
        if self.config.tls_require_client_cert:
            ca_p = Path(self.config.tls_ca_file).expanduser()
            ctx.load_verify_locations(cafile=str(ca_p))
            ctx.verify_mode = ssl.CERT_REQUIRED
        return ctx

    def _make_handler_class(self) -> type[BaseHTTPRequestHandler]:
        parent = self

        class _VoiceIngressHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                # Never log tokens, transcripts, or client details to stdout/journal
                pass

            def _send_json(self, code: int, payload: dict[str, Any]) -> None:
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(raw)

            def _check_access(self) -> bool:
                # 1. Source IP allowlist BEFORE reading any request body
                remote_ip = self.client_address[0] if self.client_address else None
                if not parent._is_ip_allowed(remote_ip):
                    with parent._lock:
                        parent._requests_rejected += 1
                    self._send_json(403, {"status": "FORBIDDEN", "error": "Source IP not allowed"})
                    return False

                # 2. Reject browser-originated requests (strictly server-to-server HA endpoint)
                if self.headers.get("Origin") or self.headers.get("Referer") or self.headers.get("Sec-Fetch-Site"):
                    with parent._lock:
                        parent._requests_rejected += 1
                    self._send_json(
                        403,
                        {"status": "FORBIDDEN", "error": "Browser requests are not permitted on voice ingress"},
                    )
                    return False

                # 3. Auth failure brute-force throttling
                if parent._check_auth_throttle():
                    with parent._lock:
                        parent._requests_rejected += 1
                    self._send_json(
                        429,
                        {
                            "status": "RATE_LIMITED",
                            "suppress_speech": True,
                            "spoken_text": "",
                            "error": "Too many failed authentication attempts",
                        },
                    )
                    return False

                # 4. Constant-time dedicated voice token verification
                presented = _extract_voice_token(self.headers)
                if not presented or not hmac.compare_digest(parent._token, presented):
                    parent._record_auth_failure()
                    self._send_json(401, {"status": "UNAUTHORIZED", "error": "Invalid or missing voice token"})
                    return False

                return True

            def _handle_unknown(self) -> None:
                remote_ip = self.client_address[0] if self.client_address else None
                if not parent._is_ip_allowed(remote_ip):
                    with parent._lock:
                        parent._requests_rejected += 1
                    self._send_json(403, {"status": "FORBIDDEN", "error": "Source IP not allowed"})
                    return
                with parent._lock:
                    parent._requests_rejected += 1
                self._send_json(
                    404,
                    {"status": "NOT_FOUND", "error": "Endpoint not available on voice ingress"},
                )

            def do_GET(self) -> None:
                path = urlparse(self.path).path
                if path != "/api/voice/health":
                    self._handle_unknown()
                    return
                if not self._check_access():
                    return
                if not parent._concurrency.acquire(blocking=False):
                    self._send_json(503, {"status": "BUSY", "error": "Voice ingress busy"})
                    return
                try:
                    policy_state = (
                        parent._policy_state_provider()
                        if parent._policy_state_provider is not None
                        else "READY"
                    )
                    with parent._lock:
                        parent._requests_handled += 1
                    self._send_json(
                        200,
                        {
                            "status": "ok",
                            "service": "vex-voice-ingress",
                            "tls": parent.config.tls_enabled,
                            "policy_state": policy_state,
                        },
                    )
                finally:
                    parent._concurrency.release()

            def do_POST(self) -> None:
                path = urlparse(self.path).path
                if path != "/api/voice/ask":
                    self._handle_unknown()
                    return
                if not self._check_access():
                    return

                # Validate Content-Type & Content-Length before acquiring worker slot / reading body
                ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                if ctype != "application/json":
                    with parent._lock:
                        parent._requests_rejected += 1
                    self._send_json(
                        415,
                        {"status": "UNSUPPORTED_MEDIA_TYPE", "error": "Content-Type must be application/json"},
                    )
                    return

                raw_len = self.headers.get("Content-Length")
                try:
                    content_len = int(raw_len) if raw_len is not None else -1
                except ValueError:
                    content_len = -1
                if content_len <= 0:
                    with parent._lock:
                        parent._requests_rejected += 1
                    self._send_json(400, {"status": "REJECTED", "error": "Valid Content-Length required"})
                    return
                if content_len > parent.config.max_body_bytes:
                    with parent._lock:
                        parent._requests_rejected += 1
                    self._send_json(
                        413,
                        {
                            "status": "PAYLOAD_TOO_LARGE",
                            "error": f"Request body exceeds {parent.config.max_body_bytes} bytes",
                        },
                    )
                    return

                if not parent._concurrency.acquire(blocking=False):
                    with parent._lock:
                        parent._requests_rejected += 1
                    self._send_json(
                        503,
                        {
                            "status": "BUSY",
                            "suppress_speech": True,
                            "spoken_text": "",
                            "error": "Voice ingress concurrency limit reached",
                        },
                    )
                    return

                try:
                    try:
                        body_bytes = self.rfile.read(content_len)
                    except (TimeoutError, socket.timeout, OSError):
                        self._send_json(
                            408,
                            {
                                "status": "TIMEOUT",
                                "suppress_speech": True,
                                "spoken_text": "",
                                "error": "Timed out reading request body",
                            },
                        )
                        return

                    try:
                        body = json.loads(body_bytes.decode("utf-8"))
                    except (UnicodeDecodeError, ValueError):
                        self._send_json(400, {"status": "REJECTED", "error": "Malformed JSON payload"})
                        return

                    if not isinstance(body, dict):
                        self._send_json(400, {"status": "REJECTED", "error": "Body must be a JSON object"})
                        return

                    unknown = set(body.keys()) - ALLOWED_ASK_FIELDS
                    if unknown:
                        self._send_json(
                            400,
                            {
                                "status": "REJECTED",
                                "error": f"Unknown fields not permitted: {sorted(unknown)}",
                            },
                        )
                        return

                    question = body.get("question")
                    request_id = body.get("request_id")
                    device_label = body.get("device_label")
                    language = body.get("language")

                    if request_id is not None:
                        if not isinstance(request_id, str) or not _SAFE_REQUEST_ID_RE.match(request_id.strip()):
                            self._send_json(
                                400, {"status": "REJECTED", "error": "Invalid request_id format"}
                            )
                            return
                        request_id = request_id.strip()

                    if device_label is not None and not isinstance(device_label, str):
                        self._send_json(400, {"status": "REJECTED", "error": "device_label must be a string"})
                        return

                    if language is not None:
                        if not isinstance(language, str) or not _SAFE_LANGUAGE_RE.match(language.strip()):
                            self._send_json(400, {"status": "REJECTED", "error": "Invalid language code"})
                            return

                    try:
                        status_code, resp = parent._ask_handler(
                            question,
                            request_id=request_id,
                            device_label=device_label,
                        )
                    except ConversationValidationError as exc:
                        self._send_json(400, {"status": "REJECTED", "error": str(exc)})
                        return
                    except Exception:
                        # Fail safely without leaking tracebacks or internal state
                        self._send_json(
                            500,
                            {
                                "status": "INTERNAL_ERROR",
                                "suppress_speech": True,
                                "spoken_text": "",
                                "error": "Voice processing error",
                            },
                        )
                        return

                    with parent._lock:
                        parent._requests_handled += 1

                    # Return strictly minimal voice contract (zero telemetry/HA/config leakage!)
                    fp_ack = resp.get("faceplate_ack") if isinstance(resp.get("faceplate_ack"), dict) else {}
                    minimal_out: dict[str, Any] = {
                        "status": resp.get("status", "OK"),
                        "turn_id": resp.get("turn_id"),
                        "request_id": resp.get("request_id", request_id),
                        "spoken_text": resp.get("spoken_text", ""),
                        "suppress_speech": bool(resp.get("suppress_speech", True)),
                        "speech_reason": resp.get("speech_reason", ""),
                        "expression": resp.get("expression"),
                        "chirp": resp.get("chirp"),
                        "faceplate_status": fp_ack.get("status"),
                    }
                    if "error" in resp:
                        minimal_out["error"] = resp["error"]
                    self._send_json(status_code, minimal_out)
                finally:
                    parent._concurrency.release()

            def do_PUT(self) -> None:
                self._handle_unknown()

            def do_DELETE(self) -> None:
                self._handle_unknown()

            def do_PATCH(self) -> None:
                self._handle_unknown()

            def do_OPTIONS(self) -> None:
                self._handle_unknown()

        return _VoiceIngressHandler

    def start(self) -> bool:
        """Start the opt-in voice ingress server in a background daemon thread.

        Fails closed (never downgrades TLS to plaintext HTTP; never raises into
        the main console or Vex Core runtime). Returns True iff listening.
        """
        with self._lock:
            if not self.config.enabled:
                return False
            if self._server is not None:
                return True

        ssl_ctx: ssl.SSLContext | None = None
        if self.config.tls_enabled:
            try:
                ssl_ctx = self._build_ssl_context()
            except (OSError, ssl.SSLError, ValueError) as exc:
                with self._lock:
                    self._state = "TLS_ERROR"
                    self._last_error = f"TLS setup failed (refusing plaintext fallback): {exc}"
                return False

        def _inc_rejected() -> None:
            with self._lock:
                self._requests_rejected += 1

        try:
            srv = _BoundedThreadingHTTPServer(
                (self.config.bind_host, self.config.port),
                self._make_handler_class(),
                socket_timeout=self.config.socket_timeout_seconds,
                max_connections=self.config.max_concurrent + 2,
                ssl_context=ssl_ctx,
                on_reject=_inc_rejected,
            )
        except OSError as exc:
            with self._lock:
                self._state = "BIND_ERROR"
                self._last_error = f"Failed to bind voice ingress listener: {exc}"
            return False

        thread = threading.Thread(
            target=srv.serve_forever,
            kwargs={"poll_interval": 0.25},
            name="vex-voice-ingress",
            daemon=True,
        )
        with self._lock:
            self._server = srv
            self._thread = thread
            self._bound_port = int(srv.server_address[1])
            self._state = "LISTENING"
            self._last_error = None
        thread.start()
        return True

    def shutdown(self, timeout_s: float = 2.0) -> None:
        """Stop the voice ingress listener cleanly without leaking sockets or threads."""
        with self._lock:
            srv = self._server
            thread = self._thread
            self._server = None
            self._thread = None
            self._bound_port = None
            if self._state == "LISTENING":
                self._state = "STOPPED"

        if srv is not None:
            try:
                srv.shutdown()
            except OSError:
                pass
            try:
                srv.server_close()
            except OSError:
                pass
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout_s)

    def get_status(self) -> dict[str, Any]:
        """Return safe status summary (never exposes tokens, file paths, or IP allowlists)."""
        with self._lock:
            return {
                "enabled": self.config.enabled,
                "state": self._state,
                "tls": bool(self.config.tls_enabled),
                "listening": self._state == "LISTENING",
                "port": self._bound_port if self._state == "LISTENING" else None,
                "max_concurrent": self.config.max_concurrent,
                "requests_handled": self._requests_handled,
                "requests_rejected": self._requests_rejected,
                "last_error": self._last_error,
            }
