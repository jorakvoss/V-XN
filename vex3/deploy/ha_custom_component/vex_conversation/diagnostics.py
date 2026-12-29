"""Diagnostics support for VEX Astromech Conversation (strictly redacts credentials)."""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import REDACTED_FIELDS


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant,
    entry: ConfigEntry,
) -> dict[str, Any]:
    """Return safe diagnostics for a config entry with all secrets redacted."""
    return {
        "entry_id": entry.entry_id,
        "title": entry.title,
        "data": async_redact_data(dict(entry.data), REDACTED_FIELDS),
    }
