"""Access control and browser-origin (CSRF) protection for command-capable endpoints.

Default policy (safe-by-default for Raspberry Pi 5 kiosk + LAN monitoring):
1. Browser-origin validation ALWAYS runs first:
   - Cross-site `Sec-Fetch-Site` headers (anything other than `same-origin` or
     `none`) are rejected.
   - If `Origin` is present, its host[:port] must match the request's `Host`
     header (or an equivalent loopback host with the same port). `Origin: null`
     is rejected.
   - If `Origin` is absent and `Referer` is present, the Referer's host[:port]
     must match the request's `Host` header.
2. Client authorization:
   - Valid `X-Vex-Token` or `Authorization: Bearer <token>` (compared via
     `hmac.compare_digest`) authorizes requests when a token is configured via
     `VEX_COMMAND_TOKEN` or `~/.config/vex/command_token`.
   - Loopback clients (`127.0.0.1`, `::1`) are allowed by default unless
     `VEX_REQUIRE_TOKEN_LOCAL=true`.
   - Non-loopback clients are denied by default unless presenting a valid token
     or `VEX_ALLOW_LAN_COMMANDS=true` (when no token is configured).
"""

from __future__ import annotations

import hmac
import ipaddress
import os
import threading
import time
from collections import deque
from pathlib import Path
from typing import Callable, Mapping
from urllib.parse import urlparse


DEFAULT_TOKEN_FILE = Path.home() / ".config" / "vex" / "command_token"
DEFAULT_OWNER_TOKEN_FILE = Path.home() / ".config" / "vex" / "owner_token"
LOOPBACK_HOSTNAMES = frozenset({"localhost", "127.0.0.1", "::1", "[::1]"})

DEFAULT_OWNER_AUTH_MAX_FAILURES = 5
DEFAULT_OWNER_AUTH_WINDOW_SECONDS = 300.0
DEFAULT_OWNER_AUTH_LOCKOUT_SECONDS = 300.0


def is_loopback_address(remote_addr: str | None) -> bool:
    """Return True iff `remote_addr` is a loopback IPv4/IPv6 address."""
    if not remote_addr:
        return False
    cleaned = remote_addr.strip()
    if cleaned.startswith("::ffff:"):
        cleaned = cleaned[7:]
    try:
        return ipaddress.ip_address(cleaned).is_loopback
    except ValueError:
        return False


def _split_host_port(netloc: str) -> tuple[str, int | None]:
    raw = netloc.strip().lower()
    if not raw:
        return "", None
    parsed = urlparse(f"http://{raw}")
    host = (parsed.hostname or "").lower()
    try:
        port = parsed.port
    except ValueError:
        return "", None
    return host, port


def _hosts_match(origin_netloc: str, request_host: str) -> bool:
    orig_host, orig_port = _split_host_port(origin_netloc)
    req_host, req_port = _split_host_port(request_host)
    if not orig_host or not req_host:
        return False
    if orig_port != req_port:
        return False
    if orig_host == req_host:
        return True
    # Allow localhost <-> 127.0.0.1 <-> ::1 equivalence on the exact same port
    if orig_host in LOOPBACK_HOSTNAMES and req_host in LOOPBACK_HOSTNAMES:
        return True
    return False


def validate_browser_origin(
    headers: Mapping[str, str],
    request_host: str | None = None,
) -> tuple[bool, str]:
    """Validate browser Origin / Referer / Sec-Fetch-Site headers against Host.

    Returns `(allowed, reason)`. Non-browser clients omitting these headers pass
    origin checks and proceed to loopback/token authorization.
    """
    lower = {k.lower(): v for k, v in headers.items()}
    host = (request_host or lower.get("host", "")).strip()

    sec_fetch_site = lower.get("sec-fetch-site", "").strip().lower()
    if sec_fetch_site and sec_fetch_site not in ("same-origin", "none"):
        return False, f"Blocked cross-origin browser request (Sec-Fetch-Site: {sec_fetch_site})"

    origin = lower.get("origin", "").strip()
    if origin:
        if origin.lower() == "null":
            return False, "Blocked request with null Origin"
        parsed = urlparse(origin)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return False, "Malformed Origin header"
        if not host:
            return False, "Missing Host header for Origin validation"
        if not _hosts_match(parsed.netloc, host):
            return False, f"Origin '{parsed.netloc}' does not match Host '{host}'"
        return True, "Origin matched Host"

    referer = lower.get("referer", "").strip()
    if referer:
        parsed = urlparse(referer)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return False, "Malformed Referer header"
        if not host:
            return False, "Missing Host header for Referer validation"
        if not _hosts_match(parsed.netloc, host):
            return False, f"Referer '{parsed.netloc}' does not match Host '{host}'"
        return True, "Referer matched Host"

    return True, "No browser origin headers present"


def load_command_token(
    env: Mapping[str, str] | None = None,
    token_file: Path | None = None,
) -> str | None:
    """Load configured command token from environment or local token file."""
    source_env = os.environ if env is None else env
    env_token = source_env.get("VEX_COMMAND_TOKEN", "").strip()
    if env_token:
        return env_token

    path = DEFAULT_TOKEN_FILE if token_file is None else token_file
    try:
        if path.is_file():
            file_token = path.read_text(encoding="utf-8").strip()
            if file_token:
                return file_token
    except OSError:
        pass
    return None


def extract_presented_token(headers: Mapping[str, str]) -> str | None:
    """Extract bearer or X-Vex-Token credential from HTTP headers."""
    lower_headers = {k.lower(): v for k, v in headers.items()}
    direct = lower_headers.get("x-vex-token", "").strip()
    if direct:
        return direct

    auth = lower_headers.get("authorization", "").strip()
    if auth.lower().startswith("bearer "):
        token = auth[7:].strip()
        if token:
            return token
    return None


def authorize_command_request(
    remote_addr: str | None,
    headers: Mapping[str, str],
    *,
    request_host: str | None = None,
    env: Mapping[str, str] | None = None,
    token_file: Path | None = None,
) -> tuple[bool, str]:
    """Check whether an incoming request may invoke a command-capable endpoint.

    Returns `(allowed, reason)`.
    """
    # 0. Always enforce browser-origin / CSRF checks first
    origin_ok, origin_reason = validate_browser_origin(headers, request_host=request_host)
    if not origin_ok:
        return False, origin_reason

    source_env = os.environ if env is None else env
    configured_token = load_command_token(env=source_env, token_file=token_file)
    presented_token = extract_presented_token(headers)
    is_local = is_loopback_address(remote_addr)

    require_token_local = (
        source_env.get("VEX_REQUIRE_TOKEN_LOCAL", "false").strip().lower()
        in ("1", "true", "yes")
    )
    allow_lan = (
        source_env.get("VEX_ALLOW_LAN_COMMANDS", "false").strip().lower()
        in ("1", "true", "yes")
    )

    # 1. Valid token authorizes (timing-safe comparison)
    if configured_token and presented_token:
        if hmac.compare_digest(configured_token, presented_token):
            return True, "Authorized via command token"
        return False, "Invalid command token"

    # 2. Loopback requests (local HP E223 kiosk / touchscreen)
    if is_local:
        if require_token_local:
            return False, "Command token required for local requests"
        return True, "Authorized loopback client"

    # 3. Remote LAN requests
    if allow_lan and not configured_token:
        return True, "Authorized via VEX_ALLOW_LAN_COMMANDS"

    if configured_token:
        return False, "Command token required for non-loopback requests"

    return False, "Command endpoints restricted to loopback by default"


# ---------- VEX 3.3 Dedicated Owner Authentication (Separate from Command Token) ----------


def load_owner_token(
    env: Mapping[str, str] | None = None,
    token_file: Path | None = None,
) -> str | None:
    """Load dedicated owner credential from outside Git (separate from command_token).

    Checks `VEX_OWNER_TOKEN`, then `VEX_OWNER_TOKEN_FILE`, then `~/.config/vex/owner_token`.
    Never falls back to `VEX_COMMAND_TOKEN` or `command_token`.
    """
    source_env = os.environ if env is None else env
    env_token = source_env.get("VEX_OWNER_TOKEN", "").strip()
    if env_token:
        return env_token

    if token_file is not None:
        path = Path(token_file).expanduser()
    else:
        env_path = source_env.get("VEX_OWNER_TOKEN_FILE", "").strip()
        path = Path(env_path).expanduser() if env_path else DEFAULT_OWNER_TOKEN_FILE

    try:
        if path.is_file():
            file_token = path.read_text(encoding="utf-8").strip()
            if file_token:
                return file_token
    except OSError:
        pass
    return None


def extract_presented_owner_token(
    headers: Mapping[str, str],
    *,
    body_token: str | None = None,
) -> str | None:
    """Extract dedicated owner credential from header (`X-Vex-Owner-Token`) or POST JSON body.

    Never reads credentials from URL query parameters.
    """
    lower_headers = {k.lower(): v for k, v in headers.items()}
    direct = lower_headers.get("x-vex-owner-token", "").strip()
    if direct:
        return direct
    if isinstance(body_token, str):
        cleaned = body_token.strip()
        if cleaned:
            return cleaned
    return None


class OwnerAuthRateLimiter:
    """Bounded, RAM-only rate limiter for failed owner authentication attempts."""

    def __init__(
        self,
        *,
        max_failures: int = DEFAULT_OWNER_AUTH_MAX_FAILURES,
        window_seconds: float = DEFAULT_OWNER_AUTH_WINDOW_SECONDS,
        lockout_seconds: float = DEFAULT_OWNER_AUTH_LOCKOUT_SECONDS,
        max_clients: int = 32,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._max_failures = max(1, int(max_failures))
        self._window_seconds = max(10.0, float(window_seconds))
        self._lockout_seconds = max(10.0, float(lockout_seconds))
        self._max_clients = max(4, int(max_clients))
        self._clock: Callable[[], float] = clock or time.monotonic
        self._failures: dict[str, deque[float]] = {}
        self._locked_until: dict[str, float] = {}

    def _prune_locked(self, now: float) -> None:
        expired_locks = [k for k, until in self._locked_until.items() if now >= until]
        for k in expired_locks:
            del self._locked_until[k]
        cutoff = now - self._window_seconds
        empty_keys = []
        for k, dq in self._failures.items():
            while dq and dq[0] < cutoff:
                dq.popleft()
            if not dq:
                empty_keys.append(k)
        for k in empty_keys:
            del self._failures[k]
        while len(self._failures) > self._max_clients:
            oldest = next(iter(self._failures))
            del self._failures[oldest]

    def check_locked(self, client_key: str) -> tuple[bool, float]:
        now = self._clock()
        with self._lock:
            self._prune_locked(now)
            until = self._locked_until.get(client_key, 0.0)
            if now < until:
                return True, round(until - now, 1)
            return False, 0.0

    def record_failure(self, client_key: str) -> int:
        now = self._clock()
        with self._lock:
            self._prune_locked(now)
            dq = self._failures.setdefault(client_key, deque(maxlen=self._max_failures + 2))
            dq.append(now)
            count = len(dq)
            if count >= self._max_failures:
                self._locked_until[client_key] = now + self._lockout_seconds
            return count

    def record_success(self, client_key: str) -> None:
        with self._lock:
            self._failures.pop(client_key, None)
            self._locked_until.pop(client_key, None)


def authorize_owner_request(
    remote_addr: str | None,
    headers: Mapping[str, str],
    *,
    request_host: str | None = None,
    body_token: str | None = None,
    env: Mapping[str, str] | None = None,
    token_file: Path | None = None,
    rate_limiter: OwnerAuthRateLimiter | None = None,
) -> tuple[bool, int, str]:
    """Authorize an owner-only localhost action (e.g. Boss Mode lease activation).

    Security guarantees:
    - Enforces CSRF / browser-origin validation first.
    - Strictly localhost-only (`is_loopback_address(remote_addr)`).
    - Localhost access alone NEVER authorizes owner escalation.
    - Requires the dedicated owner credential (separate from `command_token`).
    - Rate-limits failed authentication attempts.
    - Never reveals the configured credential in error messages.

    Returns `(allowed, http_status_code, reason)`.
    """
    origin_ok, origin_reason = validate_browser_origin(headers, request_host=request_host)
    if not origin_ok:
        return False, 403, origin_reason

    if not is_loopback_address(remote_addr):
        return False, 403, "Owner profile escalation is restricted to localhost console sessions"

    client_key = str(remote_addr or "loopback").strip()
    if rate_limiter is not None:
        locked, retry_after = rate_limiter.check_locked(client_key)
        if locked:
            return (
                False,
                429,
                f"Too many failed owner authentication attempts; retry in {int(retry_after)}s",
            )

    configured_owner_token = load_owner_token(env=env, token_file=token_file)
    if not configured_owner_token:
        return (
            False,
            503,
            "Dedicated owner credential is not configured (~/.config/vex/owner_token)",
        )

    presented = extract_presented_owner_token(headers, body_token=body_token)
    if not presented or not hmac.compare_digest(configured_owner_token, presented):
        if rate_limiter is not None:
            rate_limiter.record_failure(client_key)
        return False, 401, "Invalid or missing owner credential"

    if rate_limiter is not None:
        rate_limiter.record_success(client_key)
    return True, 200, "Owner authorized"
