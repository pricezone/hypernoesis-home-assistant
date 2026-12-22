"""Requests of the HyperNoesis platform itself, through the relay.

The Home Control instance page edits the home name of each room and the
backups of the server. Only the platform sends these: the relay takes them
from the platform's own secret alone, and the voice agent's tool calls come
with the method "tool", which the model cannot change.

Each names the Home Control instance it is for (instanceId), and only the
entry of that instance answers: a Home Assistant of one's own that took the
account's place at the relay refuses them.
"""

import asyncio
from collections.abc import Callable
from typing import Any, Final

import voluptuous as vol

from homeassistant.components.backup import DATA_MANAGER
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar

from .const import CONF_AREA_HOMES, CONF_HOME_CONTROL, DOMAIN, LOGGER
from .provision import (
    async_configure_backups,
    async_load_state,
    async_restore,
    async_wait_for_agent,
)
from .remote import async_enable_remote_api, default_home_name

PLATFORM_METHODS: Final = frozenset(
    {"areas.get", "areas.set", "backup.config", "backup.restore"}
)
MAX_HOME_NAME: Final = 50
# The answer leaves before Home Assistant restarts to restore.
RESTORE_DELAY_SECONDS: Final = 2
# Within the relay's eight seconds.
AGENT_WAIT_SECONDS: Final = 5

# Why a platform request was refused.
CODE_OTHER_HOME: Final = "home.other"
CODE_BACKUPS_OFF: Final = "backup.unavailable"
CODE_NOT_FOUND: Final = "not_found"
CODE_FAILED: Final = "tool.failed"

AREA_HOME_SCHEMA: Final = vol.Schema(
    {
        vol.Required("areaId"): vol.All(str, vol.Length(min=1, max=200)),
        # An empty name puts the room back in the default home.
        vol.Required("home"): vol.All(str, vol.Strip, vol.Length(max=MAX_HOME_NAME)),
    }
)
BACKUP_CONFIG_SCHEMA: Final = vol.Schema({vol.Required("enabled"): bool})
BACKUP_RESTORE_SCHEMA: Final = vol.Schema(
    {vol.Required("backupId"): vol.All(str, vol.Length(min=1, max=200))}
)


class PlatformRequestError(Exception):
    """A platform request that cannot be done; its message is safe to show."""

    def __init__(self, message: str, code: str = CODE_FAILED) -> None:
        """Initialize with the code the platform reads."""
        super().__init__(message)
        self.code = code


async def async_handle_platform(
    hass: HomeAssistant,
    entry: ConfigEntry,
    method: str,
    params: dict[str, Any],
    homes_changed: Callable[[], None],
) -> dict[str, Any]:
    """Answer one platform request; raises vol.Invalid for bad params."""
    instance = entry.data.get(CONF_HOME_CONTROL)
    params = dict(params)
    if instance is None or params.pop("instanceId", None) != instance:
        raise PlatformRequestError(
            "This Home Assistant is not that Home Control server.", CODE_OTHER_HOME
        )
    if method == "areas.get":
        return _areas(hass, entry)
    if method == "areas.set":
        return _set_area_home(hass, entry, AREA_HOME_SCHEMA(params), homes_changed)
    agent_id = f"{DOMAIN}.{entry.unique_id}"
    if method == "backup.config":
        enabled = BACKUP_CONFIG_SCHEMA(params)["enabled"]
        # The account's switch is read from /me, which says whether the agent
        # exists; the schedule follows.
        await entry.runtime_data.coordinator.async_refresh()
        password = None
        if enabled:
            if not await async_wait_for_agent(hass, agent_id, AGENT_WAIT_SECONDS):
                raise PlatformRequestError(
                    "Backups are off for this server.", CODE_BACKUPS_OFF
                )
            # Never a backup without the password the account's backups have.
            if (password := (await async_load_state(hass)).backup_password) is None:
                raise PlatformRequestError(
                    "This server has no backup password.", CODE_BACKUPS_OFF
                )
        async_configure_backups(hass, agent_id, enabled, password)
        return {"enabled": enabled}
    if method == "backup.restore":
        backup_id = BACKUP_RESTORE_SCHEMA(params)["backupId"]
        await _async_check_backup(hass, agent_id, backup_id)
        hass.async_create_background_task(
            _async_restore_soon(hass, agent_id, backup_id), "hypernoesis restore"
        )
        return {"started": True}
    raise PlatformRequestError(f"Unknown method {method}")


def _areas(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, Any]:
    """Return every room with the name of its home."""
    homes: dict[str, str] = entry.options.get(CONF_AREA_HOMES, {})
    default = default_home_name(hass.config.language)
    areas = sorted(
        ar.async_get(hass).async_list_areas(), key=lambda area: area.name.casefold()
    )
    return {
        "defaultHome": default,
        "areas": [
            {
                "areaId": area.id,
                "name": area.name,
                "home": homes.get(area.id) or default,
            }
            for area in areas
        ],
    }


def _set_area_home(
    hass: HomeAssistant,
    entry: ConfigEntry,
    request: dict[str, str],
    homes_changed: Callable[[], None],
) -> dict[str, Any]:
    """Name the home of one room."""
    area_id, home = request["areaId"], request["home"]
    if ar.async_get(hass).async_get_area(area_id) is None:
        raise PlatformRequestError("There is no such room.", CODE_NOT_FOUND)
    homes = dict(entry.options.get(CONF_AREA_HOMES, {}))
    if home and home != default_home_name(hass.config.language):
        homes[area_id] = home
    else:
        homes.pop(area_id, None)
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, CONF_AREA_HOMES: homes}
    )
    # The voice agent's list of devices names the homes: it is sent again.
    async_enable_remote_api(hass, entry.entry_id, homes)
    homes_changed()
    return _areas(hass, entry)


async def _async_check_backup(
    hass: HomeAssistant, agent_id: str, backup_id: str
) -> None:
    """Refuse a restore of a backup the agent does not have."""
    manager = hass.data[DATA_MANAGER]
    agent = manager.backup_agents.get(agent_id)
    if agent is None:
        raise PlatformRequestError("Backups are off for this server.", CODE_BACKUPS_OFF)
    backups = await agent.async_list_backups()
    if not any(backup.backup_id == backup_id for backup in backups):
        raise PlatformRequestError("There is no such backup.", CODE_NOT_FOUND)


async def _async_restore_soon(
    hass: HomeAssistant, agent_id: str, backup_id: str
) -> None:
    """Restore once the answer is on its way."""
    await asyncio.sleep(RESTORE_DELAY_SECONDS)
    try:
        await async_restore(hass, agent_id, backup_id, None)
    except Exception:
        LOGGER.exception("The restore of backup %s failed", backup_id)
