"""The HyperNoesis Voice integration."""

from dataclasses import dataclass

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.config_entry_oauth2_flow import OAuth2Session

from .api import HyperNoesisAuthError, HyperNoesisClient, HyperNoesisError, Voice
from .const import (
    CONF_BASE_URL,
    CONF_PIPELINE_CREATED,
    DEFAULT_BASE_URL,
    DOMAIN,
    ISSUE_NO_CREDITS,
)
from .coordinator import HyperNoesisCoordinator
from .oauth import HyperNoesisImplementation
from .pipeline import async_create_pipeline

PLATFORMS = [Platform.CONVERSATION, Platform.SENSOR, Platform.STT, Platform.TTS]


@dataclass
class HyperNoesisData:
    """Runtime data of a config entry."""

    client: HyperNoesisClient
    coordinator: HyperNoesisCoordinator
    voices: list[Voice]


type HyperNoesisConfigEntry = ConfigEntry[HyperNoesisData]


async def async_setup_entry(hass: HomeAssistant, entry: HyperNoesisConfigEntry) -> bool:
    """Set up HyperNoesis Voice from a config entry."""
    base_url = entry.data.get(CONF_BASE_URL, DEFAULT_BASE_URL)
    session = OAuth2Session(hass, entry, HyperNoesisImplementation(hass, base_url))

    async def get_token() -> str:
        await session.async_ensure_token_valid()
        return str(session.token["access_token"])

    client = HyperNoesisClient(
        hass, async_get_clientsession(hass), base_url, get_token, entry
    )
    coordinator = HyperNoesisCoordinator(hass, entry, client)
    await coordinator.async_config_entry_first_refresh()

    try:
        voices = await client.voices()
    except HyperNoesisAuthError as err:
        raise ConfigEntryAuthFailed(
            translation_domain=DOMAIN, translation_key="auth_failed"
        ) from err
    except HyperNoesisError as err:
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN, translation_key="cannot_connect"
        ) from err

    entry.runtime_data = HyperNoesisData(client, coordinator, voices)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    if not entry.data.get(CONF_PIPELINE_CREATED):
        # Only once: a pipeline the person deleted or renamed stays that way.
        await async_create_pipeline(hass, entry)
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_PIPELINE_CREATED: True}
        )
    return True


async def async_unload_entry(
    hass: HomeAssistant, entry: HyperNoesisConfigEntry
) -> bool:
    """Unload a config entry."""
    if unloaded := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        ir.async_delete_issue(hass, DOMAIN, ISSUE_NO_CREDITS)
    return unloaded
