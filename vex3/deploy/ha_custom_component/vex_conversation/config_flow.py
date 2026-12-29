"""Home Assistant UI Config Flow for VEX Astromech Conversation (VEX 3.2)."""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult
from homeassistant.helpers import selector

from .client import (
    VexAuthError,
    VexClientConfigError,
    VexConnectionError,
    VexRedirectBlockedError,
    VexTimeoutError,
    VexVoiceClient,
)
from .const import (
    CONF_BASE_URL,
    CONF_CA_CERT_PATH,
    CONF_DEVICE_LABEL,
    CONF_TIMEOUT_SECONDS,
    CONF_VOICE_TOKEN,
    DEFAULT_DEVICE_LABEL,
    DEFAULT_TIMEOUT_SECONDS,
    DOMAIN,
    MAX_TIMEOUT_SECONDS,
    MIN_TIMEOUT_SECONDS,
)


def _build_schema(defaults: dict[str, Any] | None = None) -> vol.Schema:
    d = defaults or {}
    return vol.Schema(
        {
            vol.Required(
                CONF_BASE_URL,
                default=d.get(CONF_BASE_URL, "https://"),
            ): selector.TextSelector(
                selector.TextSelectorConfig(type=selector.TextSelectorType.URL)
            ),
            vol.Required(
                CONF_VOICE_TOKEN,
                default="",
            ): selector.TextSelector(
                selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
            ),
            vol.Optional(
                CONF_CA_CERT_PATH,
                default=d.get(CONF_CA_CERT_PATH, ""),
            ): selector.TextSelector(
                selector.TextSelectorConfig(type=selector.TextSelectorType.TEXT)
            ),
            vol.Optional(
                CONF_TIMEOUT_SECONDS,
                default=d.get(CONF_TIMEOUT_SECONDS, DEFAULT_TIMEOUT_SECONDS),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=MIN_TIMEOUT_SECONDS,
                    max=MAX_TIMEOUT_SECONDS,
                    step=0.5,
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
            vol.Optional(
                CONF_DEVICE_LABEL,
                default=d.get(CONF_DEVICE_LABEL, DEFAULT_DEVICE_LABEL),
            ): selector.TextSelector(
                selector.TextSelectorConfig(type=selector.TextSelectorType.TEXT)
            ),
        }
    )


async def _validate_user_input(hass: Any, user_input: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    """Validate URL, local CA certificate, and dedicated token against live VEX voice ingress."""
    try:
        client = VexVoiceClient(
            base_url=str(user_input.get(CONF_BASE_URL, "")).strip(),
            voice_token=str(user_input.get(CONF_VOICE_TOKEN, "")).strip(),
            ca_cert_path=str(user_input.get(CONF_CA_CERT_PATH, "")).strip(),
            timeout_seconds=float(user_input.get(CONF_TIMEOUT_SECONDS, DEFAULT_TIMEOUT_SECONDS)),
        )
    except VexClientConfigError as exc:
        msg = str(exc).lower()
        if "certificate" in msg or "ca" in msg:
            return None, "invalid_ca_cert"
        if "token" in msg:
            return None, "invalid_token"
        return None, "invalid_url"

    try:
        await hass.async_add_executor_job(client.check_health)
    except VexRedirectBlockedError:
        return None, "redirect_blocked"
    except VexAuthError:
        return None, "invalid_auth"
    except (VexTimeoutError, VexConnectionError):
        return None, "cannot_connect"

    cleaned = {
        CONF_BASE_URL: client.base_url,
        CONF_VOICE_TOKEN: str(user_input[CONF_VOICE_TOKEN]).strip(),
        CONF_CA_CERT_PATH: client.ca_cert_path,
        CONF_TIMEOUT_SECONDS: client.timeout_seconds,
        CONF_DEVICE_LABEL: str(user_input.get(CONF_DEVICE_LABEL, DEFAULT_DEVICE_LABEL)).strip()[:48]
        or DEFAULT_DEVICE_LABEL,
    }
    return cleaned, None


class VexConversationConfigFlow(ConfigFlow, domain=DOMAIN):
    """UI Config Flow for configuring VEX Astromech Conversation securely."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            cleaned, err_key = await _validate_user_input(self.hass, user_input)
            if err_key is not None or cleaned is None:
                errors["base"] = err_key or "cannot_connect"
            else:
                await self.async_set_unique_id(cleaned[CONF_BASE_URL])
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title="VEX Astromech",
                    data=cleaned,
                )

        return self.async_show_form(
            step_id="user",
            data_schema=_build_schema(user_input),
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Allow updating token, URL, or CA cert path cleanly through the HA UI."""
        entry: ConfigEntry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            # Preserve existing token if left blank during non-token reconfigure
            merged = dict(user_input)
            if not str(merged.get(CONF_VOICE_TOKEN, "")).strip():
                merged[CONF_VOICE_TOKEN] = entry.data.get(CONF_VOICE_TOKEN, "")
            cleaned, err_key = await _validate_user_input(self.hass, merged)
            if err_key is not None or cleaned is None:
                errors["base"] = err_key or "cannot_connect"
            else:
                return self.async_update_reload_and_abort(entry, data=cleaned)

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=_build_schema(dict(entry.data)),
            errors=errors,
        )
