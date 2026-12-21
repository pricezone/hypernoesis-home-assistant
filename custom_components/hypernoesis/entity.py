"""Base entity for the HyperNoesis Voice integration."""

from typing import TYPE_CHECKING

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity import Entity

from .api import (
    HyperNoesisAuthError,
    HyperNoesisDailyLimitError,
    HyperNoesisError,
    HyperNoesisNoCreditsError,
    HyperNoesisRateLimitError,
)
from .const import DOMAIN, WEBSITE_URL

if TYPE_CHECKING:
    from . import HyperNoesisConfigEntry


def ha_error(error: HyperNoesisError) -> HomeAssistantError:
    """Return a translated Home Assistant error for an API error."""
    if isinstance(error, HyperNoesisNoCreditsError):
        key = "no_credits"
    elif isinstance(error, HyperNoesisDailyLimitError):
        key = "daily_limit"
    elif isinstance(error, HyperNoesisAuthError):
        key = "auth_failed"
    elif isinstance(error, HyperNoesisRateLimitError):
        key = "rate_limit"
    else:
        key = "cannot_connect"
    return HomeAssistantError(translation_domain=DOMAIN, translation_key=key)


def device_info(entry: HyperNoesisConfigEntry) -> DeviceInfo:
    """Return the service device that holds all entities of an entry."""
    return DeviceInfo(
        identifiers={(DOMAIN, entry.entry_id)},
        name="HyperNoesis",
        manufacturer="HyperNoesis",
        entry_type=DeviceEntryType.SERVICE,
        configuration_url=WEBSITE_URL,
    )


class HyperNoesisEntity(Entity):
    """An entity of the HyperNoesis service."""

    _attr_has_entity_name = True
    _attr_name = None

    def __init__(self, entry: HyperNoesisConfigEntry) -> None:
        """Initialize the entity."""
        self.entry = entry
        self.client = entry.runtime_data.client
        self._attr_unique_id = entry.entry_id
        self._attr_device_info = device_info(entry)
