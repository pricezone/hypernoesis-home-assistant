"""Linking a HyperNoesis Home Control server to its owner's account.

A Home Control server is a Home Assistant that HyperNoesis runs for one
person. When it is ordered, HyperNoesis signs that person in for this
integration and leaves the result in a read-only file in the container
(PROVISION_PATH). On start, this module turns the file into the config entry,
once per file, so the server comes connected with nothing to set up.

The same file can ask for a backup to be restored (a server that replaces
another), and carries the password of the automatic backups.

A restore brings back the .storage of the moment of the backup. What must
outlive it is kept in the backups folder, which a restore leaves as it is:
that this file was applied (APPLIED_MARKER), that its restore has started
(RESTORED_MARKER), and the current sign-in (TOKEN_CARRY_FILE). A refresh
replaces the refresh token, so the restored one no longer works; on start, a
newer carried one replaces it.

What names the server itself is put right on every start instead: the entry's
instance (_mark_home_control) and Home Assistant's own address
(_async_keep_own_address). A backup of another server brings that server's.
"""

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import tempfile
import time
from typing import Any, Final

import voluptuous as vol
from yarl import URL

from homeassistant.components.backup import DATA_MANAGER
from homeassistant.components.backup.config import ScheduleRecurrence
from homeassistant.config_entries import SOURCE_IMPORT, ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv, issue_registry as ir
from homeassistant.helpers.storage import Store
from homeassistant.util.hass_dict import HassKey

from .const import CONF_HOME_CONTROL, DOMAIN, ISSUE_RESTORE_FAILED, LOGGER

PROVISION_PATH: Final = Path("/hypernoesis/provision.json")
TOKEN_CARRY_FILE: Final = ".hypernoesis-token.json"
APPLIED_MARKER: Final = ".hypernoesis-applied-{provision_id}"
RESTORED_MARKER: Final = ".hypernoesis-restored-{provision_id}"
STORE_KEY: Final = f"{DOMAIN}.provision"
STORE_VERSION: Final = 1
DATA_PROVISIONING: HassKey[Provisioning] = HassKey(f"{DOMAIN}_provisioning")

# Carried in the import flow's data.
PROVISION_ID: Final = "provision_id"
INSTANCE_ID: Final = "instance_id"

# Nightly, settings only, the last seven.
BACKUP_COPIES: Final = 7
# How long to wait for Home Assistant to list the backup agent.
AGENT_WAIT_SECONDS: Final = 30
AGENT_POLL_SECONDS: Final = 0.25
# A restore that has not started by then is dropped: by then the person may
# have set the server up, and a late restore would undo that.
RESTORE_WINDOW_SECONDS: Final = 3600

# Ids go into file names.
_ID: Final = vol.All(str, vol.Match(r"^[A-Za-z0-9_-]+$"))

# The subscriber's place, so the server's clock and language are theirs.
_LOCALE: Final = vol.Schema(
    {
        vol.Optional("timeZone"): cv.time_zone,
        vol.Optional("country"): vol.All(str, vol.Match(r"^[A-Z]{2}$")),
        vol.Optional("language"): vol.In(["el", "en"]),
        vol.Optional("currency"): vol.All(str, vol.Match(r"^[A-Z]{3}$")),
    }
)
# The file's names, then the core configuration's.
_LOCALE_KEYS: Final = (
    ("externalUrl", "external_url"),
    ("timeZone", "time_zone"),
    ("country", "country"),
    ("language", "language"),
    ("currency", "currency"),
)

PROVISION_SCHEMA: Final = vol.Schema(
    {
        vol.Required("id"): vol.All(_ID, vol.Length(min=8, max=64)),
        vol.Required("instanceId"): vol.All(_ID, vol.Length(min=1, max=64)),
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
        # Checked apart (`_place`): a place this server cannot use is dropped,
        # never the sign-in with it.
        vol.Optional("locale", default=None): vol.Any(None, dict),
        vol.Optional("externalUrl", default=None): vol.Any(None, str),
        vol.Optional("restore", default=None): vol.Any(
            None,
            vol.Schema(
                {vol.Required("backupId"): vol.All(str, vol.Length(min=1, max=200))}
            ),
        ),
    },
    extra=vol.ALLOW_EXTRA,
)


@dataclass(frozen=True, slots=True)
class Provision:
    """What HyperNoesis left for a new Home Control server."""

    provision_id: str
    instance_id: str
    token: dict[str, Any]
    backups_enabled: bool
    backup_password: str
    restore_backup_id: str | None
    locale: dict[str, str] | None = None


@dataclass(slots=True)
class ProvisionState:
    """What this server keeps of its provision file, until a restore."""

    # The password of the automatic backups, kept for when they are turned on.
    backup_password: str | None = None
    # Whether the backups should be on, until the agent is there to do it.
    pending_backup: bool | None = None
    # {"backupId", "provisionId", "until"}: the restore asked for, and by
    # when it must have started.
    pending_restore: dict[str, Any] | None = None


@dataclass(slots=True)
class Provisioning:
    """The one store of the provision state, and its locks."""

    store: Store[dict[str, Any]]
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    carry_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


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
        instance_id=data["instanceId"],
        token=dict(data["token"]),
        backups_enabled=data["backup"]["enabled"],
        backup_password=data["backup"]["password"],
        restore_backup_id=restore["backupId"] if restore else None,
        locale=_place(data["locale"], data["externalUrl"]),
    )


def _provisioning(hass: HomeAssistant) -> Provisioning:
    if (provisioning := hass.data.get(DATA_PROVISIONING)) is None:
        provisioning = hass.data[DATA_PROVISIONING] = Provisioning(
            Store(hass, STORE_VERSION, STORE_KEY, private=True, atomic_writes=True)
        )
    return provisioning


def _state(data: Mapping[str, Any] | None) -> ProvisionState:
    data = data or {}
    pending_backup = data.get("pending_backup")
    return ProvisionState(
        backup_password=data.get("backup_password"),
        pending_backup=pending_backup if isinstance(pending_backup, bool) else None,
        pending_restore=data.get("pending_restore"),
    )


async def async_load_state(hass: HomeAssistant) -> ProvisionState:
    """Return what this server keeps of its provision file."""
    provisioning = _provisioning(hass)
    async with provisioning.lock:
        return _state(await provisioning.store.async_load())


async def async_update_state(
    hass: HomeAssistant, change: Callable[[ProvisionState], None]
) -> ProvisionState:
    """Change the state as it is now, and keep the result."""
    provisioning = _provisioning(hass)
    async with provisioning.lock:
        state = _state(await provisioning.store.async_load())
        change(state)
        await provisioning.store.async_save(
            {
                "backup_password": state.backup_password,
                "pending_backup": state.pending_backup,
                "pending_restore": state.pending_restore,
            }
        )
        return state


def backups_path(hass: HomeAssistant) -> Path:
    """Return the folder a restore leaves untouched."""
    return Path(hass.config.path("backups"))


def applied_marker(hass: HomeAssistant, provision_id: str) -> Path:
    """Return the file that says the provision file was applied."""
    return backups_path(hass) / APPLIED_MARKER.format(provision_id=provision_id)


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
    provision = await hass.async_add_executor_job(read_provision, PROVISION_PATH)
    if provision is not None:
        _mark_home_control(hass, provision.instance_id)
        await _async_keep_own_address(hass, provision)
    await async_apply_carried_token(hass)
    if provision is None:
        return
    if await hass.async_add_executor_job(
        applied_marker(hass, provision.provision_id).exists
    ):
        return
    await _async_apply_locale(hass, provision.locale)
    restore = provision.restore_backup_id
    if restore is not None and await hass.async_add_executor_job(
        restored_marker(hass, provision.provision_id).exists
    ):
        restore = None

    def change(state: ProvisionState) -> None:
        state.backup_password = provision.backup_password
        state.pending_backup = provision.backups_enabled
        state.pending_restore = (
            {
                "backupId": restore,
                "provisionId": provision.provision_id,
                "until": time.time() + RESTORE_WINDOW_SECONDS,
            }
            if restore is not None
            else None
        )

    await async_update_state(hass, change)
    # A token refreshed by an import that did not finish is newer than the
    # file's, whose refresh token it spent.
    token = provision.token
    carried = await hass.async_add_executor_job(
        read_carried_token, backups_path(hass) / TOKEN_CARRY_FILE
    )
    if carried is not None and float(carried[1]["expires_at"]) > float(
        token["expires_at"]
    ):
        token = carried[1]
    hass.async_create_task(
        _async_import(hass, provision, token), "hypernoesis provision"
    )


def _place(
    locale: dict[str, Any] | None, external_url: str | None
) -> dict[str, str] | None:
    """Return the usable part of the file's place, its external URL in it."""
    place: dict[str, str] = {}
    if locale:
        try:
            place.update(_LOCALE(locale))
        except vol.Invalid as err:
            LOGGER.warning("The provision file's place is not used: %s", err)
    if external_url is not None:
        try:
            url = cv.url(external_url)
        except vol.Invalid:
            url = None
        if url is not None and url.startswith("https://") and len(url) <= 200:
            place["externalUrl"] = url.rstrip("/")
        else:
            LOGGER.warning("The provision file's external URL is not used")
    return place or None


async def _async_apply_locale(
    hass: HomeAssistant, locale: dict[str, str] | None
) -> None:
    """Set the server's address, time zone, country, language and currency, once.

    Only with a file not applied yet: afterwards they are the person's to
    change, and a restore brings back the ones they chose.
    """
    changes = {
        key: locale[name] for name, key in _LOCALE_KEYS if name in (locale or {})
    }
    if not changes:
        return
    try:
        await hass.config.async_update(**changes)
    except (HomeAssistantError, ValueError) as err:
        LOGGER.warning("The server's place could not be set: %s", err)


def _mark_home_control(hass: HomeAssistant, instance_id: str) -> None:
    """Make the entry this server's, on every start.

    A server restored from another server's backup gets that server's entry
    back, marked with the other instance: the import, which would mark it,
    already ran before the restore.
    """
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.data.get(CONF_HOME_CONTROL) != instance_id:
            LOGGER.info("The entry is marked as this Home Control server's")
            hass.config_entries.async_update_entry(
                entry, data={**entry.data, CONF_HOME_CONTROL: instance_id}
            )


async def _async_keep_own_address(hass: HomeAssistant, provision: Provision) -> None:
    """Put this server's address in place of another HyperNoesis server's.

    A backup made on another server brings back that server's address, which
    leads nowhere once the server is gone, and the file's address was set
    before the restore ran. The start after the restore sets it again, and so
    does every other start: a server restored earlier is put right too. Any
    other address, or none (the person uses a cloud address), is the person's
    choice and stays.
    """
    own = (provision.locale or {}).get("externalUrl")
    if own is None:
        return
    changes = {
        key: own
        for key, url in (
            ("external_url", hass.config.external_url),
            ("internal_url", hass.config.internal_url),
        )
        if url is not None and _is_another_server(url, own, provision.instance_id)
    }
    if not changes:
        return
    LOGGER.info("The address of another server is replaced with this server's")
    await hass.config.async_update(**changes)


def _is_another_server(url: str, own: str, instance_id: str) -> bool:
    """Whether a URL names another server HyperNoesis runs.

    HyperNoesis names a server after its instance, in one domain:
    <instance>.<domain>. An own address of another form tells nothing about
    the other servers' names.
    """
    try:
        host, own_host = URL(url).host, URL(own).host
    except ValueError:
        return False
    if host is None or own_host is None:
        return False
    name, _, domain = own_host.partition(".")
    other, _, other_domain = host.partition(".")
    return (
        name == instance_id.lower()
        and "." in domain
        and other_domain == domain
        and other != name
    )


async def _async_import(
    hass: HomeAssistant, provision: Provision, token: dict[str, Any]
) -> None:
    """Create the entry from the provision file."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_IMPORT},
        data={
            PROVISION_ID: provision.provision_id,
            INSTANCE_ID: provision.instance_id,
            "token": token,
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
    await hass.async_add_executor_job(
        _touch, applied_marker(hass, provision.provision_id)
    )


async def async_apply_pending(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Set up the automatic backups and run the restore the provision asked for."""
    if not entry.data.get(CONF_HOME_CONTROL):
        return
    state = await async_load_state(hass)
    restore = state.pending_restore
    if restore is not None and time.time() > float(restore.get("until", 0)):
        LOGGER.error("The backup %s was not restored in time", restore["backupId"])
        _async_create_restore_issue(hass)
        state = await async_update_state(hass, _drop_restore)
    if state.pending_backup is None and state.pending_restore is None:
        return
    agent_id = f"{DOMAIN}.{entry.unique_id}"
    if state.pending_restore is None and state.pending_backup is False:
        # Off needs no agent.
        state = await async_update_state(hass, _take_pending)
        async_configure_backups(hass, agent_id, False)
        return
    if not await async_wait_for_agent(hass, agent_id):
        # Backups are off for the account, or it cannot be reached: the
        # settings wait for the next start, the restore until its deadline.
        LOGGER.info("The HyperNoesis backup agent is not available yet")
        return
    taken: dict[str, Any] = {}

    def take(state: ProvisionState) -> None:
        taken["backup"], taken["restore"] = state.pending_backup, state.pending_restore
        _take_pending(state)

    state = await async_update_state(hass, take)
    if taken["backup"] is not None:
        async_configure_backups(hass, agent_id, taken["backup"], state.backup_password)
    if (restore := taken["restore"]) is None:
        return
    marker = restored_marker(hass, restore["provisionId"])
    if await hass.async_add_executor_job(marker.exists):
        return
    # Written before the restore: the restored store no longer knows that this
    # provision's restore has run, the backups folder does.
    await hass.async_add_executor_job(_touch, marker)
    try:
        await async_restore(hass, agent_id, restore["backupId"], state.backup_password)
    except Exception:
        LOGGER.exception("The restore of backup %s failed", restore["backupId"])
        await hass.async_add_executor_job(_remove, marker)

        def again(state: ProvisionState) -> None:
            state.pending_restore = restore

        # Tried again at the next start, until its deadline.
        await async_update_state(hass, again)
        _async_create_restore_issue(hass)


def _drop_restore(state: ProvisionState) -> None:
    state.pending_restore = None


def _take_pending(state: ProvisionState) -> None:
    state.pending_backup = state.pending_restore = None


@callback
def _async_create_restore_issue(hass: HomeAssistant) -> None:
    ir.async_create_issue(
        hass,
        DOMAIN,
        ISSUE_RESTORE_FAILED,
        is_fixable=False,
        severity=ir.IssueSeverity.ERROR,
        translation_key=ISSUE_RESTORE_FAILED,
    )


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


async def async_wait_for_agent(
    hass: HomeAssistant, agent_id: str, seconds: float = AGENT_WAIT_SECONDS
) -> bool:
    """Wait for the backup manager to list the agent."""
    manager = hass.data.get(DATA_MANAGER)
    if manager is None:
        return False
    for _ in range(int(seconds / AGENT_POLL_SECONDS)):
        if agent_id in manager.backup_agents:
            return True
        await asyncio.sleep(AGENT_POLL_SECONDS)
    return agent_id in manager.backup_agents


def _touch(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()


def _remove(path: Path) -> None:
    path.unlink(missing_ok=True)


def write_carried_token(
    path: Path, unique_id: str | None, token: Mapping[str, Any]
) -> None:
    """Write the token where a restore leaves it, readable by root only.

    An older token never replaces a newer one. The account id is None before
    the account is known (an import refreshed the token, then failed).
    """
    current = read_carried_token(path)
    if current is not None:
        current_id, current_token = current
        current_expires = float(current_token["expires_at"])
        expires = float(token["expires_at"])
        if current_expires > expires or (
            current_expires == expires and current_id is not None
        ):
            return
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(
        dir=path.parent, prefix=f"{path.name}.", suffix=".tmp"
    )
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            json.dump({"unique_id": unique_id, "token": dict(token)}, file)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def read_carried_token(path: Path) -> tuple[str | None, dict[str, Any]] | None:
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
    if not isinstance(unique_id, str | None) or not isinstance(token, dict):
        return None
    return unique_id, token


async def async_write_carried_token(
    hass: HomeAssistant, unique_id: str | None, token: Mapping[str, Any]
) -> None:
    """Keep a token where a restore leaves it, one write at a time."""
    async with _provisioning(hass).carry_lock:
        await hass.async_add_executor_job(
            write_carried_token,
            backups_path(hass) / TOKEN_CARRY_FILE,
            unique_id,
            dict(token),
        )


@callback
def async_carry_token(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Keep a Home Control entry's current token where a restore leaves it."""
    token = entry.data.get("token")
    if (
        not entry.data.get(CONF_HOME_CONTROL)
        or entry.unique_id is None
        or not isinstance(token, dict)
    ):
        return
    entry.async_create_background_task(
        hass,
        async_write_carried_token(hass, entry.unique_id, token),
        "hypernoesis carry token",
    )


async def async_apply_carried_token(hass: HomeAssistant) -> None:
    """Replace an older restored token with the carried one."""
    carried = await hass.async_add_executor_job(
        read_carried_token, backups_path(hass) / TOKEN_CARRY_FILE
    )
    if carried is None or carried[0] is None:
        return
    unique_id, token = carried
    entry = hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, unique_id)
    if entry is None or not entry.data.get(CONF_HOME_CONTROL):
        return
    current = entry.data.get("token", {})
    if float(current.get("expires_at", 0)) >= float(token["expires_at"]):
        return
    LOGGER.info("The sign-in kept before a restore replaces the restored one")
    hass.config_entries.async_update_entry(entry, data={**entry.data, "token": token})
