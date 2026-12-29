"""Constants for the VEX Astromech Conversation Home Assistant integration."""

from __future__ import annotations

DOMAIN = "vex_conversation"

CONF_BASE_URL = "base_url"
CONF_VOICE_TOKEN = "voice_token"
CONF_CA_CERT_PATH = "ca_cert_path"
CONF_TIMEOUT_SECONDS = "timeout_seconds"
CONF_DEVICE_LABEL = "device_label"

DEFAULT_TIMEOUT_SECONDS = 4.0
MIN_TIMEOUT_SECONDS = 1.0
MAX_TIMEOUT_SECONDS = 10.0
DEFAULT_DEVICE_LABEL = "Assist Satellite"

# Fields strictly redacted from Home Assistant diagnostic exports
REDACTED_FIELDS = frozenset({CONF_VOICE_TOKEN, "Authorization", "X-Vex-Voice-Token"})
