"""Conversation entity for VEX Astromech (VEX 3.2 — Zero HA Device Control).

Design guarantees:
- Exposes ZERO Home Assistant device-control capabilities (`supported_features = 0`),
  calls ZERO Home Assistant services, and NEVER falls back to HA's general-purpose
  conversation/control agent.
- Honors `suppress_speech=True` (overnight standby, simulation mode, acoustic echo,
  duplicate suppression, rate limits) by returning an ACTION_DONE `IntentResponse`
  with NO speech payload set (`response.speech == {}`) and NO error response, so
  Home Assistant's Assist pipeline skips TTS synthesis without generating an
  unwanted fallback error announcement.
- Single non-retried HTTPS call per spoken turn (never retries ambiguous timeouts).
- Never logs voice tokens or operator conversation text.
"""

from __future__ import annotations

import logging
from typing import Any, Literal

from homeassistant.components.conversation import (
    ConversationEntity,
    ConversationEntityFeature,
    ConversationInput,
    ConversationResult,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import MATCH_ALL
from homeassistant.core import HomeAssistant
from homeassistant.helpers import intent
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .client import (
    VexAuthError,
    VexConnectionError,
    VexRedirectBlockedError,
    VexTimeoutError,
    VexVoiceClient,
    VexVoiceReply,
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
)

_LOGGER = logging.getLogger(__name__)


def build_intent_response(
    reply: VexVoiceReply,
    *,
    language: str,
    response_cls: Any = intent.IntentResponse,
) -> Any:
    """Convert a VexVoiceReply into a Home Assistant IntentResponse.

    - Normal daytime LIVE reply (`not suppress_speech` and non-empty `spoken_text`):
      sets plain speech so the originating Assist pipeline speaks once on the
      Echo Dot (zero vocalizer webhook call).
    - Suppressed reply (`suppress_speech=True` — overnight standby, simulation mode,
      echo/duplicate suppression, or rate limit): leaves `response.speech` empty
      (`{}`) with `ACTION_DONE` and NO error payload, avoiding unwanted fallback
      TTS announcements.
    """
    response = response_cls(language=language)
    if not reply.suppress_speech and reply.spoken_text:
        response.async_set_speech(reply.spoken_text)
    return response


def build_failure_intent_response(
    message: str,
    *,
    language: str,
    silent: bool = False,
    response_cls: Any = intent.IntentResponse,
) -> Any:
    """Build a safe, non-controlling response when VEX cannot be reached."""
    response = response_cls(language=language)
    if not silent and message:
        response.async_set_speech(message)
    return response


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the VEX Astromech conversation entity from a UI ConfigEntry."""
    client = hass.data[DOMAIN][entry.entry_id]
    device_label = str(entry.data.get(CONF_DEVICE_LABEL, DEFAULT_DEVICE_LABEL))
    async_add_entities([VexConversationEntity(entry, client, device_label)])


class VexConversationEntity(ConversationEntity):
    """Read-only, non-controlling VEX Astromech conversation agent."""

    _attr_has_entity_name = True
    _attr_name = "VEX Astromech"
    # Explicitly declare ZERO device-control features
    _attr_supported_features = ConversationEntityFeature(0)

    def __init__(
        self,
        entry: ConfigEntry,
        client: VexVoiceClient,
        device_label: str,
    ) -> None:
        self._entry = entry
        self._client = client
        self._device_label = device_label
        self._attr_unique_id = f"{entry.entry_id}_conversation"

    @property
    def supported_languages(self) -> list[str] | Literal["*"]:
        return MATCH_ALL

    async def _process_user_input(self, user_input: ConversationInput) -> ConversationResult:
        language = user_input.language or "en"
        text = (user_input.text or "").strip()
        if not text:
            resp = build_failure_intent_response("", language=language, silent=True)
            return ConversationResult(response=resp, conversation_id=user_input.conversation_id)

        try:
            reply = await self.hass.async_add_executor_job(
                lambda: self._client.ask(
                    text,
                    device_label=self._device_label,
                    language=language,
                )
            )
        except VexTimeoutError:
            # Ambiguous timeout — NEVER retry automatically!
            _LOGGER.warning("VEX voice ingress timed out (not retried)")
            resp = build_failure_intent_response(
                "Vex took too long to respond.",
                language=language,
            )
            return ConversationResult(response=resp, conversation_id=user_input.conversation_id)
        except VexAuthError:
            _LOGGER.error("VEX voice ingress rejected authentication or source IP")
            resp = build_failure_intent_response(
                "Vex rejected the voice authorization.",
                language=language,
            )
            return ConversationResult(response=resp, conversation_id=user_input.conversation_id)
        except (VexRedirectBlockedError, VexConnectionError):
            _LOGGER.warning("VEX voice ingress is unreachable or failed TLS verification")
            resp = build_failure_intent_response(
                "Vex is unreachable right now.",
                language=language,
            )
            return ConversationResult(response=resp, conversation_id=user_input.conversation_id)

        response = build_intent_response(reply, language=language)
        return ConversationResult(
            response=response,
            conversation_id=user_input.conversation_id,
        )

    async def _async_handle_message(
        self,
        user_input: ConversationInput,
        chat_log: Any,
    ) -> ConversationResult:
        """Modern Home Assistant ConversationEntity handler."""
        return await self._process_user_input(user_input)

    async def async_process(
        self,
        user_input: ConversationInput,
    ) -> ConversationResult:
        """Compatibility entry point ensuring zero fallback to general HA agents."""
        return await self._process_user_input(user_input)
