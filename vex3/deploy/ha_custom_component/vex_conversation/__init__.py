"""VEX Astromech Conversation Home Assistant custom integration (VEX 3.2)."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady

from .client import VexClientConfigError, VexVoiceClient
from .const import (
    CONF_BASE_URL,
    CONF_CA_CERT_PATH,
    CONF_TIMEOUT_SECONDS,
    CONF_VOICE_TOKEN,
    DEFAULT_TIMEOUT_SECONDS,
    DOMAIN,
)

PLATFORMS: list[Platform] = [Platform.CONVERSATION]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up VEX Astromech Conversation from a UI config entry."""
    try:
        client = VexVoiceClient(
            base_url=str(entry.data[CONF_BASE_URL]),
            voice_token=str(entry.data[CONF_VOICE_TOKEN]),
            ca_cert_path=str(entry.data.get(CONF_CA_CERT_PATH, "")),
            timeout_seconds=float(entry.data.get(CONF_TIMEOUT_SECONDS, DEFAULT_TIMEOUT_SECONDS)),
        )
    except (KeyError, VexClientConfigError) as exc:
        raise ConfigEntryNotReady(f"Invalid VEX voice ingress configuration: {exc}") from exc

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = client
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a VEX Astromech Conversation config entry."""
    unload_ok = await hass.config_entries.async_unload_entry_platforms(entry, PLATFORMS)
    if unload_ok:
        hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
    return unload_ok
