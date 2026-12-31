"""Optional local LLM provider interface and Ollama implementation for VEX 3.3 (Phase 6B).

Architecture principle:
    VEX remains the authority. The LLM is an optional conversational resource.

Security & Reliability Guarantees:
- Disabled by default: never makes any network call unless explicitly enabled in
  `~/.config/vex/llm.json` (or `VEX_LLM_CONFIG`) and not disabled by `VEX_ENABLE_LLM=false`.
- Localhost-only endpoint enforcement: strictly restricts `endpoint` to loopback
  (`127.0.0.1`, `::1`, or `localhost`, default `http://127.0.0.1:11435`) and only
  calls the explicitly supported `/api/generate` route. Never downloads/pulls models,
  never calls cloud providers, and never accepts URLs or model names from user input.
- Note on SSH tunnel scope: `vex-ollama-tunnel.service` forwards the Ollama API port,
  not per-route authorization; route restriction (`/api/generate` only) and model
  allowlisting are enforced at the application layer here.
- Proxy & redirect safety: uses `ProxyHandler({})` (zero proxy-env leakage) and a
  no-redirect handler that unconditionally rejects HTTP 3xx responses.
- Strict resource bounds: `BoundedSemaphore` concurrency (default `1`, zero unbounded
  threads or queues), zero automatic retries, bounded prompt/response/token sizes,
  and a true overall monotonic request deadline (default `3.2s`, applied across connect,
  headers, and incremental body reads so slow/trickled responses cannot outlive the budget)
  that fits inside VEX 3.2's `4.0s` HA Assist voice deadline without modifying existing HA
  or voice-ingress timeouts.
- Untrusted output handling: strips `<think>` blocks, Markdown, emojis, and stage
  directions, and safely recovers or rejects truncated sentences so VEX never speaks
  an incomplete sentence. Zero tool calling or command execution.
- Privacy: RAM-only counters; never logs full prompts or generated replies.
"""

from __future__ import annotations

import abc
import http.client
import io
import ipaddress
import json
import os
import re
import socket
import ssl
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse


DEFAULT_LLM_CONFIG_PATH = Path.home() / ".config" / "vex" / "llm.json"
DEFAULT_OLLAMA_ENDPOINT = "http://127.0.0.1:11435"
DEFAULT_OLLAMA_MODEL = "qwen3:4b-instruct"
DEFAULT_ALLOWED_MODELS: tuple[str, ...] = ("qwen3:4b-instruct", "qwen3:1.7b")
SUPPORTED_OLLAMA_ROUTE = "/api/generate"

DEFAULT_NUM_CTX = 2048
DEFAULT_NUM_PREDICT = 96
DEFAULT_TEMPERATURE = 0.6
DEFAULT_KEEP_ALIVE = "10m"
DEFAULT_TIMEOUT_SECONDS = 3.2  # Stays inside existing 4.0s HA Assist / 5.0s voice-ingress budgets
DEFAULT_MAX_CONCURRENT = 1
DEFAULT_MAX_PROMPT_CHARS = 320
DEFAULT_MAX_RESPONSE_BYTES = 16384
DEFAULT_MAX_REPLY_CHARS = 260

MIN_RECOVERED_SENTENCE_CHARS = 12
MIN_RECOVERED_SENTENCE_WORDS = 3

# Minimal, family-safe Phase 3 system prompt (Boss/Junior Crew/Guest modes deferred to Phase 4)
DEFAULT_VEX_SYSTEM_PROMPT = (
    "You are Vex (unit V-XN), a loyal, witty, playful, and respectful astromech droid companion. "
    "Answer in 1 to 2 concise spoken sentences of plain text only. "
    "Do not use Markdown, bullet points, emojis, asterisks, or stage directions. "
    "Never say the wake phrase 'Hey Vex'. "
    "Be honest when you do not know something. "
    "Never invent memories, household status, or sensor telemetry, and never claim to run commands, "
    "control smart-home devices, or unlock special personality modes."
)

_KEEP_ALIVE_RE = re.compile(r"^(-1|0|\d+[smh])$")
_MODEL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._:/-]{1,63}$")
_CLOUD_MODEL_TOKENS = (":cloud", "-cloud", "openai", "anthropic", "gemini", "claude", "gpt-")

_THINK_BLOCK_RE = re.compile(r"<think>.*?(?:</think>|$)", re.IGNORECASE | re.DOTALL)
_CODE_FENCE_RE = re.compile(r"```.*?```", re.DOTALL)
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_STAGE_WORDS = (
    r"beep|boop|chirp|whirr|sigh|chuckle|grin|wink|laugh|pause|whisper|tilt|spin|"
    r"blink|click|hum|buzz|roll|scan|shrug|nod|stare|glare|whistle|trill|warble|"
    r"squeak|happy|playful|sarcastic|soft|quiet|loud|dome|iris"
)
_STAGE_ASTERISK_VERB_RE = re.compile(rf"\*(?:{_STAGE_WORDS})[^*\n]{{0,36}}\*", re.IGNORECASE)
_STAGE_ASTERISK_EDGE_RE = re.compile(r"(?:^|(?<=[.!?]\s))\*[a-zA-Z][^*\n]{1,40}\*(?=\s|$)")
_STAGE_BRACKET_RE = re.compile(rf"[\[(](?:{_STAGE_WORDS})[^\]\)]{{0,36}}[\])]", re.IGNORECASE)
_SPEAKER_PREFIX_RE = re.compile(r"^(?:vex(?:\s*\(v-xn\))?|assistant|droid)\s*:\s*", re.IGNORECASE)
_CTRL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")
_MULTI_SPACE_RE = re.compile(r"\s+")
_EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001F9FF"
    "\U0001FA00-\U0001FAFF"
    "\U00002600-\U000027BF"
    "\U0000FE00-\U0000FE0F"
    "\U0001F1E6-\U0001F1FF"
    "]+",
    flags=re.UNICODE,
)
_SENTENCE_END_RE = re.compile(r"[.!?]+[\"')]*$")
_COMPLETE_SENTENCE_RE = re.compile(r"(.+?[.!?]+[\"')]*)(?:\s+|$)")


class _RedirectBlockedError(Exception):
    """Raised internally when Ollama endpoint attempts an HTTP 3xx redirect."""


class _DeadlineRawReader(io.RawIOBase):
    """Public-API RawIOBase adapter routing BufferedReader reads through _DeadlineSocket."""

    def __init__(self, dsock: "_DeadlineSocket") -> None:
        self._dsock = dsock

    def readable(self) -> bool:
        return True

    def readinto(self, b: bytearray | memoryview) -> int:
        return self._dsock.recv_into(b)

    def close(self) -> None:
        if not self.closed:
            super().close()
            self._dsock._release_reader()


class _DeadlineSocket:
    """Socket wrapper enforcing a single shrinking monotonic deadline across ALL I/O ops.

    Bounds request transmission (`sendall`/`send`), slowly delivered HTTP response
    headers (`makefile("rb")` -> `parse_headers` -> `recv_into`), AND slowly trickled
    response bodies (`read1` -> `recv_into`).
    """

    def __init__(self, raw_sock: socket.socket, deadline: float) -> None:
        self._sock = raw_sock
        self._deadline = deadline
        self._open_readers = 0
        self._close_requested = False

    def _apply_remaining_timeout(self) -> float:
        remaining = self._deadline - time.monotonic()
        if remaining <= 0.0:
            raise TimeoutError("Overall request deadline exceeded")
        self._sock.settimeout(remaining)
        return remaining

    def sendall(self, data: bytes | bytearray | memoryview, flags: int = 0) -> None:
        view = memoryview(data)
        total_sent = 0
        length = len(view)
        while total_sent < length:
            self._apply_remaining_timeout()
            sent = self._sock.send(view[total_sent:], flags)
            if sent == 0:
                raise OSError("Socket connection broken during request transmission")
            total_sent += sent

    def send(self, data: bytes | bytearray | memoryview, flags: int = 0) -> int:
        self._apply_remaining_timeout()
        return self._sock.send(data, flags)

    def recv(self, bufsize: int, flags: int = 0) -> bytes:
        self._apply_remaining_timeout()
        return self._sock.recv(bufsize, flags)

    def recv_into(self, buffer: bytearray | memoryview, nbytes: int = 0, flags: int = 0) -> int:
        self._apply_remaining_timeout()
        return self._sock.recv_into(buffer, nbytes, flags)

    def makefile(self, mode: str = "r", buffering: int | None = None, **_kwargs: Any) -> io.BufferedReader:
        if "b" not in mode or "r" not in mode:
            raise ValueError("_DeadlineSocket only supports 'rb' makefile mode")
        self._open_readers += 1
        bufsize = io.DEFAULT_BUFFER_SIZE if (buffering is None or buffering < 0) else max(1, buffering)
        return io.BufferedReader(_DeadlineRawReader(self), buffer_size=bufsize)

    def _release_reader(self) -> None:
        self._open_readers = max(0, self._open_readers - 1)
        if self._close_requested and self._open_readers == 0:
            self._sock.close()

    def settimeout(self, _value: float | None) -> None:
        self._apply_remaining_timeout()

    def close(self) -> None:
        self._close_requested = True
        if self._open_readers == 0:
            self._sock.close()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._sock, name)


@dataclass(frozen=True)
class LLMResult:
    """Normalized, untrusted-safe outcome of an optional LLM generation call."""

    ok: bool
    text: str
    provider: str
    model: str
    status: str
    truncated: bool = False
    latency_ms: int = 0
    detail: str = ""


@dataclass(frozen=True)
class OllamaConfig:
    enabled: bool = False
    endpoint: str = DEFAULT_OLLAMA_ENDPOINT
    model: str = DEFAULT_OLLAMA_MODEL
    allowed_models: tuple[str, ...] = DEFAULT_ALLOWED_MODELS
    num_ctx: int = DEFAULT_NUM_CTX
    num_predict: int = DEFAULT_NUM_PREDICT
    temperature: float = DEFAULT_TEMPERATURE
    keep_alive: str = DEFAULT_KEEP_ALIVE
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    max_concurrent: int = DEFAULT_MAX_CONCURRENT
    max_prompt_chars: int = DEFAULT_MAX_PROMPT_CHARS
    max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES
    max_reply_chars: int = DEFAULT_MAX_REPLY_CHARS


def _parse_bool_env(name: str, default: bool | None = None) -> bool | None:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off")


def _is_loopback_host(host: str) -> bool:
    cleaned = host.strip().lower().strip("[]")
    if cleaned == "localhost":
        return True
    try:
        return ipaddress.ip_address(cleaned).is_loopback
    except ValueError:
        return False


def _validate_local_model_name(model: str) -> tuple[bool, str]:
    clean = str(model or "").strip()
    if not _MODEL_NAME_RE.match(clean):
        return False, f"Invalid local model identifier: {clean!r}"
    low = clean.lower()
    for forbidden in _CLOUD_MODEL_TOKENS:
        if forbidden in low:
            return False, f"Cloud or remote model identifiers are forbidden: {clean!r}"
    return True, "ok"


def validate_ollama_config(cfg: OllamaConfig) -> tuple[bool, str]:
    """Validate OllamaConfig strictly (loopback-only, local models only, bounded limits)."""
    if not cfg.enabled:
        return False, "LLM provider disabled in configuration"

    parsed = urlparse(str(cfg.endpoint or "").strip())
    if parsed.scheme.lower() not in ("http", "https"):
        return False, "endpoint must use http:// or https://"
    if not parsed.hostname or not _is_loopback_host(parsed.hostname):
        return False, "endpoint must target a loopback address (127.0.0.1, ::1, or localhost)"
    if parsed.username or parsed.password:
        return False, "endpoint must not contain embedded credentials"
    if parsed.query or parsed.fragment:
        return False, "endpoint must not contain query parameters or fragments"
    if parsed.path not in ("", "/"):
        return False, "endpoint must specify only scheme, loopback host, and port"

    if not cfg.allowed_models:
        return False, "allowed_models must list at least one approved local model"
    for m in cfg.allowed_models:
        ok_m, reason_m = _validate_local_model_name(m)
        if not ok_m:
            return False, reason_m

    ok_model, reason_model = _validate_local_model_name(cfg.model)
    if not ok_model:
        return False, reason_model
    if cfg.model not in cfg.allowed_models:
        return False, f"Configured model {cfg.model!r} is not in allowed_models"

    if not _KEEP_ALIVE_RE.match(str(cfg.keep_alive).strip()):
        return False, f"Invalid keep_alive duration: {cfg.keep_alive!r}"

    return True, "Configuration valid"


def load_llm_config(
    config_path: str | Path | None = None,
) -> tuple[OllamaConfig, str | None]:
    """Load external local LLM configuration from outside Git (disabled by default)."""
    env_enable = _parse_bool_env("VEX_ENABLE_LLM", default=None)
    if env_enable is False:
        return OllamaConfig(enabled=False), "Disabled by VEX_ENABLE_LLM=false"

    if config_path is not None:
        path = Path(config_path).expanduser()
    else:
        env_path = os.environ.get("VEX_LLM_CONFIG", "").strip()
        path = Path(env_path).expanduser() if env_path else DEFAULT_LLM_CONFIG_PATH

    if not path.is_file():
        return OllamaConfig(enabled=False), "Local LLM config not found"

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return OllamaConfig(enabled=False), "LLM config must be a JSON object"
    except (OSError, ValueError) as exc:
        return OllamaConfig(enabled=False), f"Failed to read LLM config: {exc}"

    provider_name = str(raw.get("provider", "ollama")).strip().lower()
    if provider_name != "ollama":
        return OllamaConfig(enabled=False), f"Unsupported LLM provider: {provider_name!r}"

    enabled_flag = bool(raw.get("enabled", False))
    if env_enable is not None:
        enabled_flag = enabled_flag and env_enable

    raw_allowed = raw.get("allowed_models", list(DEFAULT_ALLOWED_MODELS))
    if not isinstance(raw_allowed, list):
        return OllamaConfig(enabled=False), "allowed_models must be a list of local model names"

    try:
        cfg = OllamaConfig(
            enabled=enabled_flag,
            endpoint=str(raw.get("endpoint", DEFAULT_OLLAMA_ENDPOINT)).strip().rstrip("/"),
            model=str(raw.get("model", DEFAULT_OLLAMA_MODEL)).strip(),
            allowed_models=tuple(str(m).strip() for m in raw_allowed if str(m).strip()),
            num_ctx=max(512, min(4096, int(raw.get("num_ctx", DEFAULT_NUM_CTX)))),
            num_predict=max(24, min(200, int(raw.get("num_predict", DEFAULT_NUM_PREDICT)))),
            temperature=max(0.0, min(1.2, float(raw.get("temperature", DEFAULT_TEMPERATURE)))),
            keep_alive=str(raw.get("keep_alive", DEFAULT_KEEP_ALIVE)).strip(),
            timeout_seconds=max(0.5, min(8.0, float(raw.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS)))),
            max_concurrent=max(1, min(2, int(raw.get("max_concurrent", DEFAULT_MAX_CONCURRENT)))),
            max_prompt_chars=max(64, min(600, int(raw.get("max_prompt_chars", DEFAULT_MAX_PROMPT_CHARS)))),
            max_response_bytes=max(1024, min(65536, int(raw.get("max_response_bytes", DEFAULT_MAX_RESPONSE_BYTES)))),
            max_reply_chars=max(80, min(320, int(raw.get("max_reply_chars", DEFAULT_MAX_REPLY_CHARS)))),
        )
    except (TypeError, ValueError) as exc:
        return OllamaConfig(enabled=False), f"Invalid LLM config values: {exc}"

    if not cfg.enabled:
        return cfg, "LLM provider disabled in config"

    valid, reason = validate_ollama_config(cfg)
    if not valid:
        return OllamaConfig(enabled=False), reason

    return cfg, None


def sanitize_llm_output(
    raw_text: Any,
    *,
    done_reason: str | None = None,
    max_chars: int = DEFAULT_MAX_REPLY_CHARS,
) -> tuple[bool, str, bool, str]:
    """Sanitize untrusted LLM text and safely handle truncation without incomplete sentences.

    Returns `(ok, clean_text, was_truncated, reason)`.
    """
    if not isinstance(raw_text, str):
        return False, "", False, "Model response was not a string"

    text = _THINK_BLOCK_RE.sub(" ", raw_text)
    text = _CODE_FENCE_RE.sub(" ", text)
    text = _MD_LINK_RE.sub(r"\1", text)
    # Remove bold markers first so single-asterisk stage directions are detected cleanly
    text = text.replace("**", "").replace("__", "")
    # Remove stage directions like *beeps smugly*, *chirps*, or [whirrs]
    text = _STAGE_ASTERISK_VERB_RE.sub(" ", text)
    text = _STAGE_ASTERISK_EDGE_RE.sub(" ", text)
    text = _STAGE_BRACKET_RE.sub(" ", text)
    # Remove remaining inline markdown formatting (headings, bullets, italic/backticks)
    lines: list[str] = []
    for line in text.splitlines():
        cleaned_line = re.sub(r"^\s*(?:#{1,6}\s+|[-*•]\s+|\d+\.\s+)", "", line)
        cleaned_line = cleaned_line.replace("`", "").replace("*", "")
        if cleaned_line.strip():
            lines.append(cleaned_line.strip())
    text = " ".join(lines)
    text = _EMOJI_RE.sub("", text)
    text = _CTRL_CHARS_RE.sub(" ", text)
    text = _MULTI_SPACE_RE.sub(" ", text).strip()
    text = _SPEAKER_PREFIX_RE.sub("", text).strip()

    if len(text) < 3:
        return False, "", False, "Empty model response after sanitization"

    was_truncated = str(done_reason or "").strip().lower() == "length"
    over_length = len(text) > max_chars
    if over_length:
        text = text[:max_chars].rstrip()
        was_truncated = True

    ends_cleanly = bool(_SENTENCE_END_RE.search(text))
    if not was_truncated and ends_cleanly:
        return True, text, False, "OK"

    # Attempt safe recovery to the last complete sentence boundary (never speak incomplete fragments)
    complete_sentences = [m.group(1).strip() for m in _COMPLETE_SENTENCE_RE.finditer(text)]
    if complete_sentences:
        recovered = " ".join(complete_sentences).strip()
        words = re.findall(r"[A-Za-z0-9']+", recovered)
        if len(recovered) >= MIN_RECOVERED_SENTENCE_CHARS and len(words) >= MIN_RECOVERED_SENTENCE_WORDS:
            return True, recovered, True, "TRUNCATED_RECOVERED"

    return False, "", True, "TRUNCATED_UNRECOVERABLE"


class LLMProvider(abc.ABC):
    """Modular abstract interface for optional local conversational LLM providers."""

    name: str = "base_llm"

    @property
    @abc.abstractmethod
    def enabled(self) -> bool:
        """Whether this provider is configured and enabled for inference."""

    @abc.abstractmethod
    def generate(
        self,
        prompt: str,
        *,
        system_prompt: str = DEFAULT_VEX_SYSTEM_PROMPT,
        request_id: str | None = None,
    ) -> LLMResult:
        """Generate a bounded plain-text response or return a safe failure LLMResult."""

    @abc.abstractmethod
    def get_status(self) -> dict[str, Any]:
        """Return safe status metadata (zero prompts, replies, or secrets)."""


class OllamaLLMProvider(LLMProvider):
    """Stdlib-only, localhost-only, bounded Ollama `/api/generate` provider."""

    name = "ollama"

    def __init__(
        self,
        *,
        config: OllamaConfig | None = None,
        config_path: str | Path | None = None,
    ) -> None:
        self._lock = threading.Lock()
        if config is not None:
            valid, reason = validate_ollama_config(config)
            if config.enabled and not valid:
                self.config = OllamaConfig(enabled=False)
                self._config_error: str | None = reason
            else:
                self.config = config
                self._config_error = None if config.enabled else reason
        else:
            self.config, self._config_error = load_llm_config(config_path)

        self._semaphore = threading.BoundedSemaphore(self.config.max_concurrent)
        self._parsed_endpoint = urlparse(self.config.endpoint)
        self._ssl_context = ssl.create_default_context()

        self._requests_attempted = 0
        self._requests_succeeded = 0
        self._fallbacks = 0
        self._timeouts = 0
        self._in_flight = 0
        self._last_status = "READY" if self.config.enabled else "OFF"
        self._last_latency_ms: int | None = None

    @property
    def enabled(self) -> bool:
        return bool(self.config.enabled)

    def _record_outcome(self, status: str, *, ok: bool, latency_ms: int = 0) -> None:
        with self._lock:
            self._requests_attempted += 1
            if ok:
                self._requests_succeeded += 1
            else:
                self._fallbacks += 1
                if status == "TIMEOUT":
                    self._timeouts += 1
            self._last_status = status
            self._last_latency_ms = latency_ms

    def generate(
        self,
        prompt: str,
        *,
        system_prompt: str = DEFAULT_VEX_SYSTEM_PROMPT,
        request_id: str | None = None,
        max_prompt_chars: int | None = None,
    ) -> LLMResult:
        if not self.config.enabled:
            return LLMResult(
                ok=False,
                text="",
                provider=self.name,
                model=self.config.model,
                status="DISABLED",
                detail=self._config_error or "LLM provider disabled",
            )

        clean_prompt = _MULTI_SPACE_RE.sub(" ", _CTRL_CHARS_RE.sub(" ", str(prompt or ""))).strip()
        if not clean_prompt:
            self._record_outcome("INVALID_PROMPT", ok=False)
            return LLMResult(
                ok=False,
                text="",
                provider=self.name,
                model=self.config.model,
                status="INVALID_PROMPT",
                detail="Prompt is empty",
            )
        # Allow callers passing framed bounded history to specify a higher safe cap (<= 2000 chars)
        prompt_cap = (
            max(self.config.max_prompt_chars, min(2000, int(max_prompt_chars)))
            if max_prompt_chars is not None
            else self.config.max_prompt_chars
        )
        if len(clean_prompt) > prompt_cap:
            clean_prompt = clean_prompt[:prompt_cap].rstrip()

        # Bounded concurrency: never queue or spawn unbounded inference calls
        if not self._semaphore.acquire(blocking=False):
            self._record_outcome("BUSY", ok=False)
            return LLMResult(
                ok=False,
                text="",
                provider=self.name,
                model=self.config.model,
                status="BUSY",
                detail="Local LLM provider busy; falling back to deterministic reply",
            )

        with self._lock:
            self._in_flight += 1

        t0 = time.monotonic()
        deadline = t0 + self.config.timeout_seconds
        conn: http.client.HTTPConnection | None = None
        resp: http.client.HTTPResponse | None = None
        try:
            # Strictly locked to the configured loopback endpoint + /api/generate route.
            # Uses direct http.client + _DeadlineSocket (zero proxy-env leakage, zero redirects,
            # and bounded shrinking deadline across connect, send, slow headers, and slow body).
            parsed = self._parsed_endpoint
            host = parsed.hostname or "127.0.0.1"
            scheme = parsed.scheme.lower()
            port = parsed.port or (443 if scheme == "https" else 80)

            payload = {
                "model": self.config.model,
                "system": str(system_prompt or DEFAULT_VEX_SYSTEM_PROMPT),
                "prompt": clean_prompt,
                "stream": False,
                "think": False,
                "keep_alive": self.config.keep_alive,
                "options": {
                    "num_ctx": self.config.num_ctx,
                    "num_predict": self.config.num_predict,
                    "temperature": self.config.temperature,
                },
            }
            body = json.dumps(payload).encode("utf-8")
            headers = {
                "Content-Type": "application/json",
                "Accept": "application/json",
                "Connection": "close",
            }

            # Single attempt ONLY — zero automatic retries
            try:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Overall request deadline exceeded before connect")

                if scheme == "https":
                    conn = http.client.HTTPSConnection(
                        host, port, timeout=remaining, context=self._ssl_context
                    )
                else:
                    conn = http.client.HTTPConnection(host, port, timeout=remaining)

                conn.connect()
                if conn.sock is not None:
                    conn.sock = _DeadlineSocket(conn.sock, deadline)

                conn.request("POST", SUPPORTED_OLLAMA_ROUTE, body=body, headers=headers)
                resp = conn.getresponse()
                status_code = int(resp.status)
                if 300 <= status_code < 400:
                    raise _RedirectBlockedError(
                        f"Blocked HTTP {status_code} redirect from local LLM endpoint"
                    )
                if status_code != 200:
                    elapsed = int((time.monotonic() - t0) * 1000)
                    self._record_outcome("UNAVAILABLE", ok=False, latency_ms=elapsed)
                    return LLMResult(
                        ok=False,
                        text="",
                        provider=self.name,
                        model=self.config.model,
                        status="UNAVAILABLE",
                        latency_ms=elapsed,
                        detail=f"Ollama returned HTTP {status_code}",
                    )

                # Incremental chunk reads with _DeadlineSocket enforcing remaining wall-clock budget
                chunks: list[bytes] = []
                total_bytes = 0
                max_bytes = self.config.max_response_bytes
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("Overall request deadline exceeded while reading body")
                    read_cap = min(1024, (max_bytes + 1) - total_bytes)
                    chunk = resp.read1(read_cap)
                    if not chunk:
                        break
                    total_bytes += len(chunk)
                    if total_bytes > max_bytes:
                        elapsed = int((time.monotonic() - t0) * 1000)
                        self._record_outcome("INVALID_RESPONSE", ok=False, latency_ms=elapsed)
                        return LLMResult(
                            ok=False,
                            text="",
                            provider=self.name,
                            model=self.config.model,
                            status="INVALID_RESPONSE",
                            latency_ms=elapsed,
                            detail="Ollama response exceeded maximum byte limit",
                        )
                    chunks.append(chunk)
                raw_bytes = b"".join(chunks)
            except _RedirectBlockedError as exc:
                elapsed = int((time.monotonic() - t0) * 1000)
                self._record_outcome("REDIRECT_BLOCKED", ok=False, latency_ms=elapsed)
                return LLMResult(
                    ok=False,
                    text="",
                    provider=self.name,
                    model=self.config.model,
                    status="REDIRECT_BLOCKED",
                    latency_ms=elapsed,
                    detail=str(exc),
                )
            except (TimeoutError, socket.timeout):
                elapsed = int((time.monotonic() - t0) * 1000)
                self._record_outcome("TIMEOUT", ok=False, latency_ms=elapsed)
                return LLMResult(
                    ok=False,
                    text="",
                    provider=self.name,
                    model=self.config.model,
                    status="TIMEOUT",
                    latency_ms=elapsed,
                    detail=f"Ollama exceeded overall {self.config.timeout_seconds:.1f}s deadline (no retry)",
                )
            except (http.client.HTTPException, OSError) as exc:
                elapsed = int((time.monotonic() - t0) * 1000)
                if isinstance(exc, (TimeoutError, socket.timeout)) or time.monotonic() >= deadline:
                    self._record_outcome("TIMEOUT", ok=False, latency_ms=elapsed)
                    return LLMResult(
                        ok=False,
                        text="",
                        provider=self.name,
                        model=self.config.model,
                        status="TIMEOUT",
                        latency_ms=elapsed,
                        detail=f"Ollama exceeded overall {self.config.timeout_seconds:.1f}s deadline (no retry)",
                    )
                self._record_outcome("UNAVAILABLE", ok=False, latency_ms=elapsed)
                return LLMResult(
                    ok=False,
                    text="",
                    provider=self.name,
                    model=self.config.model,
                    status="UNAVAILABLE",
                    latency_ms=elapsed,
                    detail="Local Ollama endpoint or SSH tunnel unavailable",
                )
            finally:
                if resp is not None:
                    try:
                        resp.close()
                    except OSError:
                        pass
                if conn is not None:
                    try:
                        conn.close()
                    except OSError:
                        pass

            elapsed = int((time.monotonic() - t0) * 1000)
            try:
                data = json.loads(raw_bytes.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                self._record_outcome("INVALID_RESPONSE", ok=False, latency_ms=elapsed)
                return LLMResult(
                    ok=False,
                    text="",
                    provider=self.name,
                    model=self.config.model,
                    status="INVALID_RESPONSE",
                    latency_ms=elapsed,
                    detail="Malformed JSON from Ollama",
                )

            if not isinstance(data, dict) or not isinstance(data.get("response"), str):
                self._record_outcome("INVALID_RESPONSE", ok=False, latency_ms=elapsed)
                return LLMResult(
                    ok=False,
                    text="",
                    provider=self.name,
                    model=self.config.model,
                    status="INVALID_RESPONSE",
                    latency_ms=elapsed,
                    detail="Ollama JSON missing 'response' string",
                )

            ok_text, clean_text, was_truncated, san_reason = sanitize_llm_output(
                data.get("response"),
                done_reason=data.get("done_reason"),
                max_chars=self.config.max_reply_chars,
            )
            if not ok_text:
                status = "TRUNCATED_UNRECOVERABLE" if was_truncated else "INVALID_RESPONSE"
                self._record_outcome(status, ok=False, latency_ms=elapsed)
                return LLMResult(
                    ok=False,
                    text="",
                    provider=self.name,
                    model=self.config.model,
                    status=status,
                    truncated=was_truncated,
                    latency_ms=elapsed,
                    detail=san_reason,
                )

            self._record_outcome("OK", ok=True, latency_ms=elapsed)
            return LLMResult(
                ok=True,
                text=clean_text,
                provider=self.name,
                model=self.config.model,
                status="OK",
                truncated=was_truncated,
                latency_ms=elapsed,
                detail=san_reason,
            )
        finally:
            with self._lock:
                self._in_flight = max(0, self._in_flight - 1)
            self._semaphore.release()

    def _display_state_locked(self) -> str:
        if not self.config.enabled:
            return "OFF"
        if self._in_flight > 0:
            return "ACTIVE"
        raw = self._last_status
        if raw in ("OK", "READY"):
            return "READY"
        if raw == "BUSY":
            return "BUSY"
        if raw == "TIMEOUT":
            return "TIMEOUT"
        if raw == "UNAVAILABLE":
            return "OFFLINE"
        if raw in ("INVALID_RESPONSE", "TRUNCATED_UNRECOVERABLE", "REDIRECT_BLOCKED", "INVALID_PROMPT"):
            return "FALLBACK"
        return "READY"

    def get_status(self) -> dict[str, Any]:
        """Return safe RAM-only status summary (zero prompts, replies, or sensitive data)."""
        with self._lock:
            return {
                "enabled": self.config.enabled,
                "provider": self.name if self.config.enabled else "none",
                "model": self.config.model if self.config.enabled else None,
                "state": self._last_status if self.config.enabled else "DISABLED",
                "display_state": self._display_state_locked(),
                "num_ctx": self.config.num_ctx,
                "num_predict": self.config.num_predict,
                "timeout_seconds": self.config.timeout_seconds,
                "max_concurrent": self.config.max_concurrent,
                "requests_attempted": self._requests_attempted,
                "requests_succeeded": self._requests_succeeded,
                "fallbacks": self._fallbacks,
                "timeouts": self._timeouts,
                "last_latency_ms": self._last_latency_ms,
                "last_error": self._config_error if not self.config.enabled else None,
            }
