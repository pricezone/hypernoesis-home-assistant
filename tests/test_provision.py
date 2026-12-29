"""Tests of linking a Home Control server from its provision file."""

from collections.abc import Generator
import json
from pathlib import Path
import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.hypernoesis.const import (
    CONF_HOME_CONTROL,
    CONF_REMOTE_CONTROL,
    DOMAIN,
    ISSUE_RESTORE_FAILED,
)
from custom_components.hypernoesis.provision import (
    BACKUP_COPIES,
    TOKEN_CARRY_FILE,
    ProvisionState,
    applied_marker,
    async_apply_carried_token,
    async_apply_pending,
    async_load_state,
    async_provision,
    async_update_state,
    read_carried_token,
    read_provision,
    restored_marker,
    write_carried_token,
)
from homeassistant.components.backup import DATA_MANAGER
from homeassistant.components.backup.config import ScheduleRecurrence
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_LLM_HASS_API
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component

from .conftest import API_URL, ME, NEW_TOKEN, TOKEN_URL, USER_ID, calls

PASSWORD = "backup-password-0123456789"
PROVISION_ID = "provision-0001"
INSTANCE_ID = "instance-1"
AGENT_ID = f"{DOMAIN}.{USER_ID}"
ME_WITH_BACKUPS = {**ME, "homeControl": {"instanceId": INSTANCE_ID, "backups": True}}
RESTORE_BACKUP = (
    "homeassistant.components.backup.manager.BackupManager.async_restore_backup"
)


def write_provision(
    path: Path,
    *,
    provision_id: str = PROVISION_ID,
    expires_in: float = 3600,
    restore: str | None = None,
    enabled: bool = True,
    locale: dict[str, str] | None = None,
    external_url: str | None = None,
) -> None:
    """Write a provision file as HyperNoesis leaves it."""
    path.write_text(
        json.dumps(
            {
                "id": provision_id,
                "instanceId": INSTANCE_ID,
                "token": {
                    "access_token": "access-9",
                    "refresh_token": "refresh-9",
                    "token_type": "Bearer",
                    "expires_at": time.time() + expires_in,
                },
                "backup": {"password": PASSWORD, "enabled": enabled},
                "restore": {"backupId": restore} if restore else None,
                **({"locale": locale} if locale else {}),
                **({"externalUrl": external_url} if external_url else {}),
            }
        ),
        encoding="utf-8",
    )


@pytest.fixture
def expected_lingering_timers() -> bool:
    """The nightly backup schedule keeps its timer."""
    return True


@pytest.fixture(autouse=True)
def no_relay() -> Generator[MagicMock]:
    """Keep the relay connection out of these tests."""
    with patch("custom_components.hypernoesis.HyperNoesisRelay") as relay:
        yield relay


@pytest.fixture
def api(aioclient_mock: AiohttpClientMocker) -> AiohttpClientMocker:
    """Answer the account (with Home Control backups), voices and backups."""
    aioclient_mock.get(f"{API_URL}/me", json=ME_WITH_BACKUPS)
    aioclient_mock.get(f"{API_URL}/voices", json={"voices": [{"id": "v"}]})
    aioclient_mock.get(f"{API_URL}/backups", json={"backups": []})
    aioclient_mock.post(TOKEN_URL, json=NEW_TOKEN)
    return aioclient_mock


async def start(hass: HomeAssistant) -> None:
    """Start the integration as configuration.yaml names it on the server."""
    assert await async_setup_component(hass, "homeassistant", {})
    assert await async_setup_component(hass, DOMAIN, {DOMAIN: {}})
    # The backup settings and the restore wait for the agent in the background.
    await hass.async_block_till_done(wait_background_tasks=True)


def entries(hass: HomeAssistant) -> list[Any]:
    """Return the integration's entries."""
    return hass.config_entries.async_entries(DOMAIN)


def home_control(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Make an entry the one of a Home Control server."""
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_HOME_CONTROL: INSTANCE_ID}
    )


def touch(path: Path) -> None:
    """Create a marker file and its folder."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()


async def exists(hass: HomeAssistant, path: Path) -> bool:
    """Return whether a file exists, off the event loop."""
    return await hass.async_add_executor_job(path.exists)


def forget(state: ProvisionState) -> None:
    """Forget everything, as the store of an older server's backup does."""
    state.backup_password = state.pending_backup = state.pending_restore = None


async def test_no_file_no_entry(hass: HomeAssistant, api: AiohttpClientMocker) -> None:
    """A Home Assistant of one's own, with no file, is left alone."""
    await start(hass)
    assert entries(hass) == []
    assert calls(api, "GET", f"{API_URL}/me") == []


async def test_provision_creates_entry(
    hass: HomeAssistant, api: AiohttpClientMocker, provision_path: Path
) -> None:
    """The file becomes a connected Home Control entry with control from /voice on."""
    write_provision(provision_path)
    await start(hass)

    [entry] = entries(hass)
    assert entry.unique_id == USER_ID
    assert entry.state is ConfigEntryState.LOADED
    assert entry.data["token"]["access_token"] == "access-9"
    assert entry.data[CONF_HOME_CONTROL] == INSTANCE_ID
    assert entry.options[CONF_REMOTE_CONTROL] is True
    assert entry.options[CONF_LLM_HASS_API] == ["assist"]
    assert await exists(hass, applied_marker(hass, PROVISION_ID))


async def test_expired_token_is_refreshed_first(
    hass: HomeAssistant, api: AiohttpClientMocker, provision_path: Path
) -> None:
    """A server claimed long after its order refreshes the token, then links."""
    write_provision(provision_path, expires_in=-10)
    await start(hass)

    [entry] = entries(hass)
    assert entry.data["token"]["access_token"] == NEW_TOKEN["access_token"]
    assert entry.data["token"]["refresh_token"] == NEW_TOKEN["refresh_token"]


async def test_unreachable_account_retries_next_start(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, provision_path: Path
) -> None:
    """Without an answer from HyperNoesis nothing is linked, and nothing is marked."""
    aioclient_mock.get(f"{API_URL}/me", status=503)
    write_provision(provision_path)
    await start(hass)

    assert entries(hass) == []
    assert not await exists(hass, applied_marker(hass, PROVISION_ID))


async def test_refreshed_token_outlives_a_failed_link(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    provision_path: Path,
    backups_dir: Path,
) -> None:
    """A refresh spends the file's refresh token: the new one is kept and used next."""
    aioclient_mock.post(TOKEN_URL, json=NEW_TOKEN)
    aioclient_mock.get(f"{API_URL}/me", status=503)
    write_provision(provision_path, expires_in=-10)
    await start(hass)
    assert entries(hass) == []
    carried = await hass.async_add_executor_job(
        read_carried_token, backups_dir / TOKEN_CARRY_FILE
    )
    assert carried is not None
    assert carried[0] is None
    assert carried[1]["refresh_token"] == NEW_TOKEN["refresh_token"]

    # The next start: the account answers, and the spent token is not sent again.
    aioclient_mock.clear_requests()
    aioclient_mock.post(TOKEN_URL, json=NEW_TOKEN)
    aioclient_mock.get(f"{API_URL}/me", json=ME_WITH_BACKUPS)
    aioclient_mock.get(f"{API_URL}/voices", json={"voices": [{"id": "v"}]})
    aioclient_mock.get(f"{API_URL}/backups", json={"backups": []})
    await async_provision(hass)
    await hass.async_block_till_done(wait_background_tasks=True)

    [entry] = entries(hass)
    assert entry.data["token"]["refresh_token"] == NEW_TOKEN["refresh_token"]
    assert calls(aioclient_mock, "POST", TOKEN_URL) == []


async def test_existing_entry_keeps_its_sign_in(
    hass: HomeAssistant,
    api: AiohttpClientMocker,
    provision_path: Path,
    config_entry: MockConfigEntry,
) -> None:
    """An entry already there when the file is first read keeps its sign-in.

    The file's token may be spent, so it is neither refreshed nor used; the
    entry is marked as this Home Control server's.
    """
    config_entry.add_to_hass(hass)
    write_provision(provision_path, expires_in=-10)
    await start(hass)

    assert entries(hass) == [config_entry]
    assert config_entry.data["token"]["access_token"] == "access-1"
    assert config_entry.data[CONF_HOME_CONTROL] == INSTANCE_ID
    assert calls(api, "POST", TOKEN_URL) == []
    assert await exists(hass, applied_marker(hass, PROVISION_ID))


async def test_restored_entry_of_another_server_is_marked_again(
    hass: HomeAssistant,
    api: AiohttpClientMocker,
    provision_path: Path,
    backups_dir: Path,
    config_entry: MockConfigEntry,
) -> None:
    """A replacement server, after the restore of the old server's backup.

    The import already ran (its marker is in backups/), and the restored entry
    names the old instance: the start marks it as this server's again, the
    carried sign-in replaces the restored one and the backup agent is back.
    """
    write_provision(provision_path)
    await hass.async_add_executor_job(touch, applied_marker(hass, PROVISION_ID))
    newer = {
        **config_entry.data["token"],
        "access_token": "access-new",
        "expires_at": config_entry.data["token"]["expires_at"] + 600,
    }
    await hass.async_add_executor_job(
        write_carried_token,
        backups_dir / TOKEN_CARRY_FILE,
        config_entry.unique_id,
        newer,
    )
    config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        config_entry, data={**config_entry.data, CONF_HOME_CONTROL: "instance-old"}
    )
    await start(hass)

    assert entries(hass) == [config_entry]
    assert config_entry.data[CONF_HOME_CONTROL] == INSTANCE_ID
    assert config_entry.data["token"]["access_token"] == "access-new"
    assert AGENT_ID in hass.data[DATA_MANAGER].backup_agents
    assert calls(api, "POST", TOKEN_URL) == []


GREEK = {
    "timeZone": "Europe/Athens",
    "country": "GR",
    "language": "el",
    "currency": "EUR",
}


async def test_first_start_takes_the_subscribers_place(
    hass: HomeAssistant, api: AiohttpClientMocker, provision_path: Path
) -> None:
    """Time zone, country, language and currency come from the file."""
    write_provision(provision_path, locale=GREEK)
    await start(hass)

    assert hass.config.time_zone == "Europe/Athens"
    assert hass.config.country == "GR"
    assert hass.config.language == "el"
    assert hass.config.currency == "EUR"
    assert len(entries(hass)) == 1


async def test_applied_file_keeps_the_persons_place(
    hass: HomeAssistant, api: AiohttpClientMocker, provision_path: Path
) -> None:
    """Once applied, the place is the person's to change."""
    write_provision(provision_path, locale=GREEK)
    await hass.async_add_executor_job(touch, applied_marker(hass, PROVISION_ID))
    zone = hass.config.time_zone
    await start(hass)

    assert hass.config.time_zone == zone
    assert hass.config.country != "GR"


def test_unknown_time_zone_drops_only_the_place(provision_path: Path) -> None:
    """A place this server cannot use is dropped; the sign-in still links it."""
    write_provision(provision_path, locale={"timeZone": "Mars/Olympus"})
    provision = read_provision(provision_path)
    assert provision is not None
    assert provision.locale is None


def test_external_url_must_be_https(provision_path: Path) -> None:
    """Only an https address of reasonable length is taken."""
    write_provision(provision_path, external_url="http://abc.hypernoesis.app")
    provision = read_provision(provision_path)
    assert provision is not None
    assert provision.locale is None


async def test_first_start_takes_the_servers_address(
    hass: HomeAssistant, api: AiohttpClientMocker, provision_path: Path
) -> None:
    """The server's public address becomes Home Assistant's external URL."""
    write_provision(provision_path, external_url="https://abc.hypernoesis.app/")
    await start(hass)

    assert hass.config.external_url == "https://abc.hypernoesis.app"


HERE = "https://instance-1.hypernoesis.app"
THERE = "https://instance-old.hypernoesis.app"


@pytest.mark.parametrize(
    ("restored", "expected"),
    [
        pytest.param(THERE, HERE, id="another server's address"),
        pytest.param(f"{THERE}/", HERE, id="written with a slash"),
        pytest.param(HERE, HERE, id="this server's address"),
        pytest.param(
            "https://home.example.org", "https://home.example.org", id="the person's"
        ),
        pytest.param(
            "https://hypernoesis.app.example.org",
            "https://hypernoesis.app.example.org",
            id="only looks like ours",
        ),
        pytest.param(
            "http://192.168.1.5:8123", "http://192.168.1.5:8123", id="at home"
        ),
        pytest.param(None, None, id="none, as with a cloud address"),
    ],
)
async def test_restored_address_of_another_server_is_replaced(
    hass: HomeAssistant,
    api: AiohttpClientMocker,
    provision_path: Path,
    restored: str | None,
    expected: str | None,
) -> None:
    """A restored backup names the server it was made on; that address is gone.

    The file was applied before the restore, so its address is not set again:
    the start puts this server's in place of the other's, and leaves an address
    of the person's own as it is.
    """
    write_provision(provision_path, external_url=HERE)
    await hass.async_add_executor_job(touch, applied_marker(hass, PROVISION_ID))
    await hass.config.async_update(external_url=restored, internal_url=restored)
    await start(hass)

    assert hass.config.external_url == expected
    assert hass.config.internal_url == expected


async def test_replaced_address_is_kept_in_the_store(
    hass: HomeAssistant,
    api: AiohttpClientMocker,
    provision_path: Path,
    hass_storage: dict[str, Any],
) -> None:
    """The next start reads this server's address, not the restored one."""
    write_provision(provision_path, external_url=HERE)
    await hass.async_add_executor_job(touch, applied_marker(hass, PROVISION_ID))
    await hass.config.async_update(external_url=THERE)
    await start(hass)

    assert hass_storage["core.config"]["data"]["external_url"] == HERE


@pytest.mark.parametrize("address", ["https://home.example.org", None])
async def test_address_not_named_after_the_server_replaces_nothing(
    hass: HomeAssistant,
    api: AiohttpClientMocker,
    provision_path: Path,
    address: str | None,
) -> None:
    """Which addresses are HyperNoesis's shows only in this server's own name."""
    write_provision(provision_path, external_url=address)
    await hass.async_add_executor_job(touch, applied_marker(hass, PROVISION_ID))
    await hass.config.async_update(external_url="https://other.example.org")
    await start(hass)

    assert hass.config.external_url == "https://other.example.org"


def test_locale_is_optional(provision_path: Path) -> None:
    """A file without a place still links the server."""
    write_provision(provision_path)
    provision = read_provision(provision_path)
    assert provision is not None
    assert provision.locale is None


async def test_applied_file_is_not_read_again(
    hass: HomeAssistant,
    api: AiohttpClientMocker,
    provision_path: Path,
    backups_dir: Path,
) -> None:
    """The same file twice links once, also after a restore replaced the store."""
    write_provision(provision_path)
    await hass.async_add_executor_job(touch, applied_marker(hass, PROVISION_ID))
    assert applied_marker(hass, PROVISION_ID).parent == backups_dir
    await start(hass)

    assert entries(hass) == []


async def test_backups_are_set_up(
    hass: HomeAssistant, api: AiohttpClientMocker, provision_path: Path
) -> None:
    """Nightly, settings only, seven copies, encrypted with the given password."""
    write_provision(provision_path)
    await start(hass)

    config = hass.data[DATA_MANAGER].config.data
    assert config.create_backup.agent_ids == [AGENT_ID]
    assert config.create_backup.include_database is False
    assert config.create_backup.password == PASSWORD
    assert config.retention.copies == BACKUP_COPIES
    assert config.schedule.recurrence is ScheduleRecurrence.DAILY
    assert config.automatic_backups_configured is True
    state = await async_load_state(hass)
    assert state.pending_backup is None
    # Kept for when the platform turns the backups on again.
    assert state.backup_password == PASSWORD


async def test_backups_off_need_no_agent(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, provision_path: Path
) -> None:
    """A server ordered with backups off says so at once, without the agent."""
    me = {**ME, "homeControl": {"instanceId": INSTANCE_ID, "backups": False}}
    aioclient_mock.get(f"{API_URL}/me", json=me)
    aioclient_mock.get(f"{API_URL}/voices", json={"voices": [{"id": "v"}]})
    write_provision(provision_path, enabled=False)
    with patch("custom_components.hypernoesis.provision.AGENT_WAIT_SECONDS", 60):
        await start(hass)

    config = hass.data[DATA_MANAGER].config.data
    assert AGENT_ID not in hass.data[DATA_MANAGER].backup_agents
    assert config.create_backup.agent_ids == []
    assert config.schedule.recurrence is ScheduleRecurrence.NEVER
    assert (await async_load_state(hass)).pending_backup is None


async def test_restore_runs_once(
    hass: HomeAssistant, api: AiohttpClientMocker, provision_path: Path
) -> None:
    """A server that replaces another restores the backup, once."""
    write_provision(provision_path, restore="backup-7")
    restore = AsyncMock()
    with patch(RESTORE_BACKUP, restore):
        await start(hass)

        restore.assert_awaited_once()
        assert restore.await_args.args == ("backup-7",)
        assert restore.await_args.kwargs["agent_id"] == AGENT_ID
        assert restore.await_args.kwargs["password"] == PASSWORD
        assert restore.await_args.kwargs["restore_database"] is False
        assert restore.await_args.kwargs["restore_homeassistant"] is True
        assert await exists(hass, restored_marker(hass, PROVISION_ID))

        # After the restore, the store is the old server's: the backups folder
        # says the file was applied and its restore has run.
        await async_update_state(hass, forget)
        await async_provision(hass)
        [entry] = entries(hass)

        def pending(state: ProvisionState) -> None:
            state.pending_restore = {
                "backupId": "backup-7",
                "provisionId": PROVISION_ID,
                "until": time.time() + 600,
            }

        await async_update_state(hass, pending)
        await async_apply_pending(hass, entry)
        await hass.async_block_till_done(wait_background_tasks=True)

    restore.assert_awaited_once()


async def test_late_restore_is_dropped(
    hass: HomeAssistant, api: AiohttpClientMocker, provision_path: Path
) -> None:
    """A restore that could not start in time never runs over later settings."""
    write_provision(provision_path, restore="backup-7")
    restore = AsyncMock()
    with (
        patch("custom_components.hypernoesis.provision.RESTORE_WINDOW_SECONDS", -1),
        patch(RESTORE_BACKUP, restore),
    ):
        await start(hass)

    restore.assert_not_awaited()
    assert (await async_load_state(hass)).pending_restore is None
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_RESTORE_FAILED)
    # The backups are set up all the same.
    assert hass.data[DATA_MANAGER].config.data.create_backup.agent_ids == [AGENT_ID]


async def test_failed_restore_waits_for_the_next_start(
    hass: HomeAssistant, api: AiohttpClientMocker, provision_path: Path
) -> None:
    """A restore that fails is reported, and tried again before its deadline."""
    write_provision(provision_path, restore="backup-7")
    with patch(RESTORE_BACKUP, AsyncMock(side_effect=OSError("disk full"))):
        await start(hass)

    assert not await exists(hass, restored_marker(hass, PROVISION_ID))
    pending = (await async_load_state(hass)).pending_restore
    assert pending is not None
    assert pending["backupId"] == "backup-7"
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_RESTORE_FAILED)


async def test_carried_token_replaces_an_older_restored_one(
    hass: HomeAssistant, config_entry: MockConfigEntry, backups_dir: Path
) -> None:
    """The token kept in the backups folder wins over the one a backup brought back."""
    home_control(hass, config_entry)
    newer = {**config_entry.data["token"], "access_token": "access-new"}
    newer["expires_at"] = config_entry.data["token"]["expires_at"] + 600
    write_carried_token(backups_dir / TOKEN_CARRY_FILE, USER_ID, newer)

    await async_apply_carried_token(hass)
    assert config_entry.data["token"]["access_token"] == "access-new"


async def test_carried_token_is_for_home_control_only(
    hass: HomeAssistant, config_entry: MockConfigEntry, backups_dir: Path
) -> None:
    """A Home Assistant of one's own neither reads nor writes a carried token."""
    config_entry.add_to_hass(hass)
    newer = {**config_entry.data["token"], "access_token": "access-new"}
    newer["expires_at"] = config_entry.data["token"]["expires_at"] + 600
    write_carried_token(backups_dir / TOKEN_CARRY_FILE, USER_ID, newer)

    await async_apply_carried_token(hass)
    assert config_entry.data["token"]["access_token"] == "access-1"


def test_carried_token_never_goes_back(tmp_path: Path) -> None:
    """An older token never replaces a newer one; the account id fills in."""
    path = tmp_path / TOKEN_CARRY_FILE
    newer = {"access_token": "a-2", "refresh_token": "r-2", "expires_at": 2000.0}
    older = {"access_token": "a-1", "refresh_token": "r-1", "expires_at": 1000.0}
    write_carried_token(path, None, newer)
    write_carried_token(path, USER_ID, older)
    assert read_carried_token(path) == (None, newer)
    write_carried_token(path, USER_ID, newer)
    assert read_carried_token(path) == (USER_ID, newer)
    write_carried_token(path, None, newer)
    assert read_carried_token(path) == (USER_ID, newer)
    assert path.stat().st_mode & 0o777 == 0o600
    assert [file.name for file in tmp_path.iterdir()] == [TOKEN_CARRY_FILE]


@pytest.mark.parametrize("is_home_control", [True, False])
async def test_refresh_is_carried(
    hass: HomeAssistant,
    api: AiohttpClientMocker,
    config_entry: MockConfigEntry,
    backups_dir: Path,
    is_home_control: bool,
) -> None:
    """A refresh writes the new token where a restore leaves it, on Home Control."""
    if is_home_control:
        home_control(hass, config_entry)
    else:
        config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        config_entry,
        data={
            **config_entry.data,
            "token": {**config_entry.data["token"], "expires_at": 0},
        },
    )
    await start(hass)

    path = backups_dir / TOKEN_CARRY_FILE
    carried = await hass.async_add_executor_job(read_carried_token, path)
    if not is_home_control:
        assert carried is None
        return
    assert carried is not None
    assert carried[0] == USER_ID
    assert carried[1]["refresh_token"] == NEW_TOKEN["refresh_token"]


def test_broken_file_is_ignored(tmp_path: Path) -> None:
    """A file that is not a provision is logged and left unused."""
    path = tmp_path / "provision.json"
    path.write_text('{"id": "short"}', encoding="utf-8")
    assert read_provision(path) is None
    path.write_text("not json", encoding="utf-8")
    assert read_provision(path) is None
    assert read_provision(tmp_path / "missing.json") is None
    write_provision(path, provision_id="../../etc/passwd")
    assert read_provision(path) is None
