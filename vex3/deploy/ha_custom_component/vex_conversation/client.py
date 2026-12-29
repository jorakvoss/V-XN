"""Strict verified-HTTPS client for VEX 3.2 Voice Ingress.

Security guarantees:
- HTTPS only: strictly rejects `http://` and never downgrades TLS to plaintext.
- Certificate verification ALWAYS enabled (`ssl.CERT_REQUIRED`, `check_hostname=True`,
  TLS 1.2+); supports trusting a locally issued CA or leaf cert via `ca_cert_path`.
- Zero redirect following: blocks HTTP 3xx responses so Bearer credentials can
  never be forwarded to another host or downgraded.
- Single attempt only: never automatically retries ambiguous voice timeouts.
- Zero credential or transcript logging.
"""

from __future__ import annotations

import json
import socket
import ssl
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .const import DEFAULT_TIMEOUT_SECONDS, MAX_TIMEOUT_SECONDS, MIN_TIMEOUT_SECONDS


class VexClientError(Exception):
    """Base error for VEX voice ingress communication."""


class VexClientConfigError(VexClientError):
    """Raised when URL, CA certificate, or token configuration is invalid."""


class VexRedirectBlockedError(VexClientError):
    """Raised when the remote server returns a 3xx redirect (blocked to protect credentials)."""


class VexAuthError(VexClientError):
    """Raised on HTTP 401/403 authentication or IP allowlist rejection."""


class VexTimeoutError(VexClientError):
    """Raised on connect/read timeout (never automatically retried)."""


class VexConnectionError(VexClientError):
    """Raised on unreachable host, TLS handshake error, or 5xx server error."""


@dataclass(frozen=True)
class VexVoiceReply:
    """Normalized voice response returned by VEX 3.2 Voice Ingress."""

    status: str
    spoken_text: str
    suppress_speech: bool
    speech_reason: str = ""
    turn_id: str | None = None
    request_id: str | None = None
    expression: str | None = None
    chirp: str | None = None
    faceplate_status: str | None = None


def validate_https_url(raw_url: str) -> str:
    """Strictly require a clean `https://host[:port]` URL (rejects HTTP & embedded creds)."""
    if not isinstance(raw_url, str) or not raw_url.strip():
        raise VexClientConfigError("Base URL is required")
    cleaned = raw_url.strip().rstrip("/")
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() != "https":
        raise VexClientConfigError(
            "Only verified https:// URLs are permitted; HTTP connections are not allowed"
        )
    if not parsed.hostname:
        raise VexClientConfigError("Base URL must include a valid host or IP")
    if parsed.username or parsed.password:
        raise VexClientConfigError("Credentials must not be embedded in the URL")
    if parsed.query or parsed.fragment:
        raise VexClientConfigError("Base URL must not contain query parameters or fragments")
    if parsed.path not in ("", "/"):
        raise VexClientConfigError("Base URL should specify only scheme, host, and port")
    return cleaned


def build_verified_ssl_context(ca_cert_path: str = "") -> ssl.SSLContext:
    """Build a strictly verified TLS 1.2+ SSLContext (never disables verification)."""
    ca_clean = str(ca_cert_path or "").strip()
    if ca_clean:
        ca_file = Path(ca_clean)
        if not ca_file.is_file():
            raise VexClientConfigError(f"CA certificate file not found: {ca_clean}")
        try:
            ctx = ssl.create_default_context(cafile=str(ca_file))
        except (OSError, ssl.SSLError) as exc:
            raise VexClientConfigError(f"Failed to load CA certificate: {exc}") from exc
    else:
        ctx = ssl.create_default_context()

    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    return ctx


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Unconditionally block HTTP redirects so Bearer tokens are never forwarded."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise VexRedirectBlockedError(
            f"Blocked HTTP {code} redirect to prevent credential forwarding or TLS downgrade"
        )


class VexVoiceClient:
    """Single-attempt, verified-HTTPS, no-redirect client for VEX 3.2 Voice Ingress."""

    def __init__(
        self,
        *,
        base_url: str,
        voice_token: str,
        ca_cert_path: str = "",
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        self.base_url = validate_https_url(base_url)
        token_clean = str(voice_token or "").strip()
        if len(token_clean) < 16:
            raise VexClientConfigError("Dedicated voice token must be at least 16 characters")
        self._voice_token = token_clean
        self.ca_cert_path = str(ca_cert_path or "").strip()
        self.timeout_seconds = max(
            MIN_TIMEOUT_SECONDS, min(MAX_TIMEOUT_SECONDS, float(timeout_seconds))
        )
        self._ssl_context = build_verified_ssl_context(self.ca_cert_path)
        self._opener = urllib.request.build_opener(
            _NoRedirectHandler(),
            urllib.request.HTTPSHandler(context=self._ssl_context),
        )

    def _request_json(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        url = f"{self.base_url}{path}"
        headers = {
            "Authorization": f"Bearer {self._voice_token}",
            "Accept": "application/json",
        }
        data: bytes | None = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(payload).encode("utf-8")

        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with self._opener.open(req, timeout=self.timeout_seconds) as resp:
                raw = resp.read(16384).decode("utf-8", errors="replace")
                return int(resp.status), json.loads(raw)
        except VexRedirectBlockedError:
            raise
        except urllib.error.HTTPError as err:
            try:
                raw = err.read(4096).decode("utf-8", errors="replace")
            finally:
                err.close()
            try:
                body = json.loads(raw)
            except ValueError:
                body = {}
            code = int(err.code)
            if code in (401, 403):
                raise VexAuthError(f"VEX voice ingress rejected credentials or source IP (HTTP {code})") from err
            if code == 429:
                return code, body
            if code == 503:
                return code, body
            raise VexConnectionError(f"VEX voice ingress returned HTTP {code}") from err
        except (TimeoutError, socket.timeout) as exc:
            # Ambiguous timeout — NEVER retry automatically!
            raise VexTimeoutError("Timed out waiting for VEX voice ingress") from exc
        except urllib.error.URLError as exc:
            reason = getattr(exc, "reason", exc)
            if isinstance(reason, (TimeoutError, socket.timeout)):
                raise VexTimeoutError("Timed out waiting for VEX voice ingress") from exc
            if isinstance(reason, ssl.SSLError):
                raise VexConnectionError(f"TLS verification failed: {reason}") from exc
            raise VexConnectionError(f"Unable to reach VEX voice ingress: {reason}") from exc
        except ValueError as exc:
            raise VexConnectionError("Malformed JSON response from VEX voice ingress") from exc

    def check_health(self) -> dict[str, Any]:
        """Verify HTTPS connectivity, certificate trust, and dedicated token."""
        status_code, body = self._request_json("GET", "/api/voice/health")
        if status_code != 200 or body.get("status") != "ok":
            raise VexConnectionError(f"Unexpected health response (HTTP {status_code})")
        return body

    def ask(
        self,
        question: str,
        *,
        request_id: str | None = None,
        device_label: str | None = None,
        language: str | None = None,
    ) -> VexVoiceReply:
        """Send a single non-retried spoken question to VEX 3.2 Voice Ingress."""
        req_id = (request_id or f"ha_{uuid.uuid4().hex[:16]}").strip()
        payload: dict[str, Any] = {
            "question": str(question),
            "request_id": req_id,
        }
        if device_label:
            payload["device_label"] = str(device_label)[:48]
        if language:
            payload["language"] = str(language)[:16]

        status_code, body = self._request_json("POST", "/api/voice/ask", payload=payload)
        if status_code in (429, 503):
            return VexVoiceReply(
                status=str(body.get("status", "RATE_LIMITED" if status_code == 429 else "BUSY")),
                spoken_text="",
                suppress_speech=True,
                speech_reason=str(body.get("speech_reason", "RATE_LIMITED")),
                request_id=req_id,
            )

        suppress = bool(body.get("suppress_speech", True))
        spoken = "" if suppress else str(body.get("spoken_text", "")).strip()
        return VexVoiceReply(
            status=str(body.get("status", "OK")),
            spoken_text=spoken,
            suppress_speech=suppress or (spoken == ""),
            speech_reason=str(body.get("speech_reason", "")),
            turn_id=body.get("turn_id"),
            request_id=body.get("request_id", req_id),
            expression=body.get("expression"),
            chirp=body.get("chirp"),
            faceplate_status=body.get("faceplate_status"),
        )
