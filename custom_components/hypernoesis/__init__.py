"""The HyperNoesis Voice integration."""

from dataclasses import dataclass

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv, issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.config_entry_oauth2_flow import OAuth2Session
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.typing import ConfigType

from .api import (
    HyperNoesisAuthError,
    HyperNoesisClient,
    HyperNoesisError,
    Voice,
    no_credits_issue_id,
)
from .backup import has_backups
from .const import (
    CONF_AREA_HOMES,
    CONF_BASE_URL,
    CONF_PIPELINE_CREATED,
    CONF_RELAY_STOPPED,
    CONF_REMOTE_CONTROL,
    DEFAULT_BASE_URL,
    DOMAIN,
    LOGGER,
    SIGNAL_BACKUP_AGENTS,
)
from .coordinator import HyperNoesisCoordinator
from .oauth import (
    HyperNoesisImplementation,
    async_revoke_refresh_token,
    async_warn_base_url,
)
from .pipeline import async_create_pipeline
from .provision import async_apply_pending, async_carry_token, async_provision
from .relay import (
    HyperNoesisRelay,
    async_create_relay_issue,
    async_delete_relay_issues,
    relay_url_from_environment,
)
from .remote import async_disable_remote_api, async_enable_remote_api
from .smarthome import HyperNoesisSmartHome, async_remove_stores

PLATFORMS = [Platform.CONVERSATION, Platform.SENSOR, Platform.STT, Platform.TTS]

# A Home Control server names the integration in configuration.yaml, so that
# it starts before it has an entry and links itself (provision.py).
CONFIG_SCHEMA = cv.empty_config_schema(DOMAIN)


@dataclass
class HyperNoesisData:
    """Runtime data of a config entry."""

    client: HyperNoesisClient
    coordinator: HyperNoesisCoordinator
    voices: list[Voice]
    relay: HyperNoesisRelay | None = None
    smarthome: HyperNoesisSmartHome | None = None


type HyperNoesisConfigEntry = ConfigEntry[HyperNoesisData]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Link a Home Control server to its account, when it has a provision file."""
    await async_provision(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: HyperNoesisConfigEntry) -> bool:
    """Set up HyperNoesis Voice from a config entry."""
    base_url = entry.data.get(CONF_BASE_URL, DEFAULT_BASE_URL)
    if base_url != DEFAULT_BASE_URL:
        async_warn_base_url(hass, base_url)
    session = OAuth2Session(hass, entry, HyperNoesisImplementation(hass, base_url))
    carried: str | None = None

    async def get_token(refused: str | None) -> str:
        nonlocal carried
        if refused is not None and session.token.get("access_token") == refused:
            # Mark the refused token as expired; the session then refreshes it
            # under its lock, once, also when several requests were refused.
            hass.config_entries.async_update_entry(
                entry, data={**entry.data, "token": {**session.token, "expires_at": 0}}
            )
        await session.async_ensure_token_valid()
        if (refresh := session.token.get("refresh_token")) != carried:
            # A refresh replaced the refresh token: keep the new one where a
            # restore leaves it.
            carried = refresh
            async_carry_token(hass, entry)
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

    await _async_start_relay(hass, entry)
    _async_watch_backups(hass, entry)
    async_carry_token(hass, entry)
    entry.async_create_background_task(
        hass, async_apply_pending(hass, entry), "hypernoesis provision settings"
    )
    return True


@callback
def _async_watch_backups(hass: HomeAssistant, entry: HyperNoesisConfigEntry) -> None:
    """Tell the backup manager when the account's backup agent comes or goes.

    The manager lists the agents of loaded entries only, so it is told once
    the entry is loaded, and again as it unloads.
    """
    coordinator = entry.runtime_data.coordinator
    had = has_backups(entry)

    @callback
    def changed() -> None:
        nonlocal had
        has = has_backups(entry)
        if has != had:
            had = has
            async_dispatcher_send(hass, SIGNAL_BACKUP_AGENTS)

    @callback
    def state_changed() -> None:
        if had and entry.state in (
            ConfigEntryState.LOADED,
            ConfigEntryState.UNLOAD_IN_PROGRESS,
        ):
            async_dispatcher_send(hass, SIGNAL_BACKUP_AGENTS)

    entry.async_on_unload(coordinator.async_add_listener(changed))
    entry.async_on_unload(entry.async_on_state_change(state_changed))


async def _async_start_relay(
    hass: HomeAssistant, entry: HyperNoesisConfigEntry
) -> None:
    """Connect to the relay when control from /voice is on.

    Alexa and Google Home reach the home through the relay too.
    """
    if not entry.options.get(CONF_REMOTE_CONTROL):
        async_delete_relay_issues(hass, entry.entry_id)
        return
    if stopped := entry.options.get(CONF_RELAY_STOPPED):
        # Stopped by the relay; saving the options connects again.
        async_create_relay_issue(hass, entry.entry_id, stopped)
        return
    try:
        url = relay_url_from_environment()
    except ValueError:
        LOGGER.error(
            "Control from /voice is off: the relay address in "
            "HYPERNOESIS_RELAY_URL must use wss, except for localhost"
        )
        return
    api = async_enable_remote_api(
        hass, entry.entry_id, entry.options.get(CONF_AREA_HOMES, {})
    )
    smarthome = HyperNoesisSmartHome(hass, entry, entry.runtime_data.client)
    # Also stops it when the setup fails after this point.
    entry.async_on_unload(smarthome.async_stop)
    await smarthome.async_start()
    entry.runtime_data.smarthome = smarthome
    relay = HyperNoesisRelay(
        hass,
        entry,
        entry.runtime_data.client,
        api,
        url=url,
        token_expires_at=lambda: entry.data.get("token", {}).get("expires_at"),
        smarthome=smarthome,
    )
    entry.runtime_data.relay = relay
    relay.async_start()


async def async_unload_entry(
    hass: HomeAssistant, entry: HyperNoesisConfigEntry
) -> bool:
    """Unload a config entry."""
    if (relay := entry.runtime_data.relay) is not None:
        # Turning control from /voice off closes the connection at once.
        await relay.async_stop()
        entry.runtime_data.relay = None
    if (smarthome := entry.runtime_data.smarthome) is not None:
        await smarthome.async_stop()
        entry.runtime_data.smarthome = None
    async_disable_remote_api(hass, entry.entry_id)
    if unloaded := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        ir.async_delete_issue(hass, DOMAIN, no_credits_issue_id(entry.entry_id))
    return unloaded


async def async_remove_entry(
    hass: HomeAssistant, entry: HyperNoesisConfigEntry
) -> None:
    """Tell the server to forget the sign-in of a removed entry."""
    async_delete_relay_issues(hass, entry.entry_id)
    await async_remove_stores(hass, entry.entry_id)
    if refresh_token := entry.data.get("token", {}).get("refresh_token"):
        await async_revoke_refresh_token(
            hass, entry.data.get(CONF_BASE_URL, DEFAULT_BASE_URL), refresh_token
        )
