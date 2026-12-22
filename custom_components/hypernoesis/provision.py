"""Linking a HyperNoesis Home Control server to its owner's account.

A Home Control server is a Home Assistant that HyperNoesis runs for one
person. When it is ordered, HyperNoesis signs that person in for this
integration and leaves the result in a read-only file in the container
(PROVISION_PATH). On start, this module turns the file into the config entry,
once per file, so the server comes connected with nothing to set up.

The same file can ask for a backup to be restored (a server that replaces
another), and carries the password of the automatic backups.

A restore brings back the .storage of the moment of the backup, with the
sign-in of that moment, which the server has refreshed since: a refresh
replaces the refresh token, so the old one no longer works. The current
token is therefore kept, after every refresh, in the backups folder, which a
restore leaves as it is (TOKEN_CARRY_FILE); on start, a newer one there
replaces the restored one.
"""

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
import json
import os
from pathlib import Path
from typing import Any, Final

import voluptuous as vol

from homeassistant.components.backup import DATA_MANAGER
from homeassistant.components.backup.config import ScheduleRecurrence
from homeassistant.config_entries import SOURCE_IMPORT, ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.storage import Store

from .const import DOMAIN, LOGGER

PROVISION_PATH: Final = Path("/hypernoesis/provision.json")
TOKEN_CARRY_FILE: Final = ".hypernoesis-token.json"
RESTORED_MARKER: Final = ".hypernoesis-restored-{provision_id}"
STORE_KEY: Final = f"{DOMAIN}.provision"
STORE_VERSION: Final = 1

# The provision id, carried in the import flow's data.
PROVISION_ID: Final = "provision_id"

# Nightly, settings only, the last seven.
BACKUP_COPIES: Final = 7
# How long to wait for Home Assistant to list the backup agent.
AGENT_WAIT_SECONDS: Final = 30
AGENT_POLL_SECONDS: Final = 0.25

PROVISION_SCHEMA: Final = vol.Schema(
    {
        vol.Required("id"): vol.All(str, vol.Length(min=8, max=200)),
        vol.Required("token"): vol.Schema(
            {
                vol.Required("access_token"): vol.All(str, vol.Length(min=1)),
                vol.Required("refresh_token"): vol.All(str, vol.Length(min=1)),
                vol.Required("expires_at"): vol.Coerce(float),
            },
            extra=vol.ALLOW_EXTRA,
        ),
        vol.Required("backup"): vol.Schema(
            {
                vol.Required("password"): vol.All(str, vol.Length(min=16, max=200)),
                vol.Required("enabled"): bool,
            }
        ),
        vol.Optional("restore", default=None): vol.Any(
            None,
            vol.Schema({vol.Required("backupId"): vol.All(str, vol.Length(min=1))}),
        ),
    },
    extra=vol.ALLOW_EXTRA,
)


@dataclass(frozen=True, slots=True)
class Provision:
    """What HyperNoesis left for a new Home Control server."""

    provision_id: str
    token: dict[str, Any]
    backups_enabled: bool
    backup_password: str
    restore_backup_id: str | None


@dataclass(slots=True)
class ProvisionState:
    """What this server has done with its provision file."""

    applied: str | None = None
    pending_backup: dict[str, Any] | None = None
    # {"backupId": ..., "provisionId": ...}: the provision that asked for it.
    pending_restore: dict[str, str] | None = None


def read_provision(path: Path) -> Provision | None:
    """Return the provision file, or None when there is none or it is broken."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        data = PROVISION_SCHEMA(raw)
    except FileNotFoundError:
        return None
    except (OSError, ValueError, vol.Invalid) as err:
        LOGGER.error("The provision file %s cannot be used: %s", path, err)
        return None
    restore = data["restore"]
    return Provision(
        provision_id=data["id"],
        token=dict(data["token"]),
        backups_enabled=data["backup"]["enabled"],
        backup_password=data["backup"]["password"],
        restore_backup_id=restore["backupId"] if restore else None,
    )


def _store(hass: HomeAssistant) -> Store[dict[str, Any]]:
    return Store(hass, STORE_VERSION, STORE_KEY, private=True, atomic_writes=True)


async def async_load_state(hass: HomeAssistant) -> ProvisionState:
    """Return what was done with the provision file so far."""
    data = await _store(hass).async_load() or {}
    return ProvisionState(
        applied=data.get("applied"),
        pending_backup=data.get("pending_backup"),
        pending_restore=data.get("pending_restore"),
    )


async def async_save_state(hass: HomeAssistant, state: ProvisionState) -> None:
    """Keep what was done with the provision file."""
    await _store(hass).async_save(
        {
            "applied": state.applied,
            "pending_backup": state.pending_backup,
            "pending_restore": state.pending_restore,
        }
    )


def backups_path(hass: HomeAssistant) -> Path:
    """Return the folder a restore leaves untouched."""
    return Path(hass.config.path("backups"))


def restored_marker(hass: HomeAssistant, provision_id: str) -> Path:
    """Return the file that says the provision's restore has started."""
    return backups_path(hass) / RESTORED_MARKER.format(provision_id=provision_id)


async def async_provision(hass: HomeAssistant) -> None:
    """Apply a new provision file, before any entry is set up.

    A newer carried token goes in first: after a restore, it replaces the
    sign-in the backup brought back. The backup settings and the restore wait
    in the store for the entry's setup, which has the backup agent; the
    import itself runs once the integration is set up (a flow that creates
    an entry sets it up, which waits for the integration).
    """
    await async_apply_carried_token(hass)
    provision = await hass.async_add_executor_job(read_provision, PROVISION_PATH)
    if provision is None:
        return
    state = await async_load_state(hass)
    if state.applied == provision.provision_id:
        return
    restore = provision.restore_backup_id
    if restore is not None and await hass.async_add_executor_job(
        restored_marker(hass, provision.provision_id).exists
    ):
        restore = None
    state.pending_backup = {
        "enabled": provision.backups_enabled,
        "password": provision.backup_password,
    }
    state.pending_restore = (
        {"backupId": restore, "provisionId": provision.provision_id}
        if restore is not None
        else None
    )
    await async_save_state(hass, state)
    hass.async_create_task(_async_import(hass, provision), "hypernoesis provision")


async def _async_import(hass: HomeAssistant, provision: Provision) -> None:
    """Create or update the entry from the provision file."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_IMPORT},
        data={
            PROVISION_ID: provision.provision_id,
            "token": provision.token,
        },
    )
    if (
        result["type"] is not FlowResultType.CREATE_ENTRY
        and result.get("reason") != "provisioned"
    ):
        # Not applied (the account could not be reached): tried again on the
        # next start.
        LOGGER.warning("The server could not be linked yet: %s", result.get("reason"))
        return
    state = await async_load_state(hass)
    state.applied = provision.provision_id
    await async_save_state(hass, state)


async def async_apply_pending(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Set up the automatic backups and run the restore the provision asked for."""
    state = await async_load_state(hass)
    pending, restore = state.pending_backup, state.pending_restore
    if pending is None and restore is None:
        return
    agent_id = f"{DOMAIN}.{entry.unique_id}"
    if not await _async_wait_for_agent(hass, agent_id):
        # Backups are off for the account, or it cannot be reached: the
        # settings wait for the next start.
        LOGGER.info("The HyperNoesis backup agent is not available yet")
        return
    # Read again: the import may have marked the file applied meanwhile.
    state = await async_load_state(hass)
    state.pending_backup = state.pending_restore = None
    await async_save_state(hass, state)
    password = pending["password"] if pending else None
    if pending is not None:
        async_configure_backups(hass, agent_id, pending["enabled"], password)
    if restore is not None:
        # Written before the restore: the restored store no longer knows that
        # this provision's restore has run, the backups folder does.
        await hass.async_add_executor_job(
            _touch, restored_marker(hass, restore["provisionId"])
        )
        await async_restore(hass, agent_id, restore["backupId"], password)


async def async_restore(
    hass: HomeAssistant, agent_id: str, backup_id: str, password: str | None
) -> None:
    """Restore the settings of a backup; Home Assistant restarts to do it."""
    manager = hass.data[DATA_MANAGER]
    if password is None:
        password = manager.config.data.create_backup.password
    LOGGER.info("Restoring the HyperNoesis backup %s", backup_id)
    await manager.async_restore_backup(
        backup_id,
        agent_id=agent_id,
        password=password,
        restore_addons=None,
        restore_database=False,
        restore_folders=None,
        restore_homeassistant=True,
    )


@callback
def async_configure_backups(
    hass: HomeAssistant, agent_id: str, enabled: bool, password: str | None = None
) -> None:
    """Back up the settings to HyperNoesis every night, or stop doing so."""
    manager = hass.data[DATA_MANAGER]
    agent_ids = [
        other
        for other in manager.config.data.create_backup.agent_ids
        if other != agent_id
    ]
    if enabled:
        agent_ids.append(agent_id)
    create_backup: dict[str, Any] = {
        "agent_ids": agent_ids,
        "include_database": False,
        "include_all_addons": False,
        "include_addons": None,
        "include_folders": None,
    }
    if password is not None:
        create_backup["password"] = password
    manager.config.update(
        automatic_backups_configured=True,
        create_backup=create_backup,
        retention={"copies": BACKUP_COPIES, "days": None},
        schedule={
            "recurrence": ScheduleRecurrence.DAILY
            if agent_ids
            else ScheduleRecurrence.NEVER,
            "days": [],
            "time": None,
        },
    )


async def _async_wait_for_agent(hass: HomeAssistant, agent_id: str) -> bool:
    """Wait for the backup manager to list the agent."""
    manager = hass.data.get(DATA_MANAGER)
    if manager is None:
        return False
    for _ in range(int(AGENT_WAIT_SECONDS / AGENT_POLL_SECONDS)):
        if agent_id in manager.backup_agents:
            return True
        await asyncio.sleep(AGENT_POLL_SECONDS)
    return agent_id in manager.backup_agents


def _touch(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()


def write_carried_token(path: Path, unique_id: str, token: Mapping[str, Any]) -> None:
    """Write the token where a restore leaves it, readable by root only."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as file:
        json.dump({"unique_id": unique_id, "token": dict(token)}, file)
    temporary.replace(path)


def read_carried_token(path: Path) -> tuple[str, dict[str, Any]] | None:
    """Return the carried account id and token, if there are any."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        unique_id = data["unique_id"]
        token = data["token"]
        float(token["expires_at"])
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError) as err:
        LOGGER.warning("The carried sign-in cannot be used: %s", err)
        return None
    if not isinstance(unique_id, str) or not isinstance(token, dict):
        return None
    return unique_id, token


@callback
def async_carry_token(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Keep the entry's current token where a restore leaves it."""
    token = entry.data.get("token")
    if entry.unique_id is None or not isinstance(token, dict):
        return
    path = backups_path(hass) / TOKEN_CARRY_FILE
    hass.async_add_executor_job(write_carried_token, path, entry.unique_id, token)


async def async_apply_carried_token(hass: HomeAssistant) -> None:
    """Replace an older restored token with the carried one."""
    carried = await hass.async_add_executor_job(
        read_carried_token, backups_path(hass) / TOKEN_CARRY_FILE
    )
    if carried is None:
        return
    unique_id, token = carried
    entry = hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, unique_id)
    if entry is None:
        return
    current = entry.data.get("token", {})
    if float(current.get("expires_at", 0)) >= float(token["expires_at"]):
        return
    LOGGER.info("The sign-in kept before a restore replaces the restored one")
    hass.config_entries.async_update_entry(entry, data={**entry.data, "token": token})
