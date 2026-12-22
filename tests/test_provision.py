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

from custom_components.hypernoesis.const import CONF_REMOTE_CONTROL, DOMAIN
from custom_components.hypernoesis.provision import (
    BACKUP_COPIES,
    TOKEN_CARRY_FILE,
    ProvisionState,
    async_apply_carried_token,
    async_load_state,
    async_provision,
    async_save_state,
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
from homeassistant.setup import async_setup_component

from .conftest import API_URL, ME, NEW_TOKEN, TOKEN_URL, USER_ID, calls

PASSWORD = "backup-password-0123456789"
PROVISION_ID = "provision-0001"
AGENT_ID = f"{DOMAIN}.{USER_ID}"
ME_WITH_BACKUPS = {**ME, "homeControl": {"backups": True}}


def write_provision(
    path: Path,
    *,
    provision_id: str = PROVISION_ID,
    expires_in: float = 3600,
    restore: str | None = None,
    enabled: bool = True,
) -> None:
    """Write a provision file as HyperNoesis leaves it."""
    path.write_text(
        json.dumps(
            {
                "id": provision_id,
                "token": {
                    "access_token": "access-9",
                    "refresh_token": "refresh-9",
                    "token_type": "Bearer",
                    "expires_at": time.time() + expires_in,
                },
                "backup": {"password": PASSWORD, "enabled": enabled},
                "restore": {"backupId": restore} if restore else None,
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


async def test_no_file_no_entry(hass: HomeAssistant, api: AiohttpClientMocker) -> None:
    """A Home Assistant of one's own, with no file, is left alone."""
    await start(hass)
    assert entries(hass) == []
    assert calls(api, "GET", f"{API_URL}/me") == []


async def test_provision_creates_entry(
    hass: HomeAssistant, api: AiohttpClientMocker, provision_path: Path
) -> None:
    """The file becomes a connected entry with control from /voice on."""
    write_provision(provision_path)
    await start(hass)

    [entry] = entries(hass)
    assert entry.unique_id == USER_ID
    assert entry.state is ConfigEntryState.LOADED
    assert entry.data["token"]["access_token"] == "access-9"
    assert entry.options[CONF_REMOTE_CONTROL] is True
    assert entry.options[CONF_LLM_HASS_API] == ["assist"]
    assert (await async_load_state(hass)).applied == PROVISION_ID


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
    assert (await async_load_state(hass)).applied is None


@pytest.mark.parametrize(
    ("expires_in", "kept"), [(1800, "access-1"), (7200, "access-9")]
)
async def test_existing_entry_keeps_the_newer_token(
    hass: HomeAssistant,
    api: AiohttpClientMocker,
    provision_path: Path,
    config_entry: MockConfigEntry,
    expires_in: float,
    kept: str,
) -> None:
    """An entry of the same account gets the file's token only when it is newer."""
    config_entry.add_to_hass(hass)
    write_provision(provision_path, expires_in=expires_in)
    await start(hass)

    assert entries(hass) == [config_entry]
    assert config_entry.data["token"]["access_token"] == kept
    assert (await async_load_state(hass)).applied == PROVISION_ID


async def test_applied_file_is_not_read_again(
    hass: HomeAssistant, api: AiohttpClientMocker, provision_path: Path
) -> None:
    """The same file twice links once."""
    write_provision(provision_path)
    await async_save_state(hass, ProvisionState(applied=PROVISION_ID))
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


async def test_restore_runs_once(
    hass: HomeAssistant, api: AiohttpClientMocker, provision_path: Path
) -> None:
    """A server that replaces another restores the backup, once."""
    write_provision(provision_path, restore="backup-7")
    restore = AsyncMock()
    with patch(
        "homeassistant.components.backup.manager.BackupManager.async_restore_backup",
        restore,
    ):
        await start(hass)

    restore.assert_awaited_once()
    assert restore.await_args.args == ("backup-7",)
    assert restore.await_args.kwargs["agent_id"] == AGENT_ID
    assert restore.await_args.kwargs["password"] == PASSWORD
    assert restore.await_args.kwargs["restore_database"] is False
    assert restore.await_args.kwargs["restore_homeassistant"] is True
    assert await hass.async_add_executor_job(restored_marker(hass, PROVISION_ID).exists)

    # After the restore, the store is the old server's: the file is new to it,
    # but the marker in the backups folder says its restore has run.
    await async_save_state(hass, ProvisionState())
    await async_provision(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert (await async_load_state(hass)).pending_restore is None


async def test_carried_token_replaces_an_older_restored_one(
    hass: HomeAssistant, config_entry: MockConfigEntry, backups_dir: Path
) -> None:
    """The token kept in the backups folder wins over the one a backup brought back."""
    config_entry.add_to_hass(hass)
    newer = {**config_entry.data["token"], "access_token": "access-new"}
    newer["expires_at"] = config_entry.data["token"]["expires_at"] + 600
    write_carried_token(backups_dir / TOKEN_CARRY_FILE, USER_ID, newer)

    await async_apply_carried_token(hass)
    assert config_entry.data["token"]["access_token"] == "access-new"

    older = {**newer, "access_token": "access-old", "expires_at": 0}
    write_carried_token(backups_dir / TOKEN_CARRY_FILE, USER_ID, older)
    await async_apply_carried_token(hass)
    assert config_entry.data["token"]["access_token"] == "access-new"


async def test_refresh_is_carried(
    hass: HomeAssistant,
    api: AiohttpClientMocker,
    config_entry: MockConfigEntry,
    backups_dir: Path,
) -> None:
    """A refresh writes the new token where a restore leaves it, root only."""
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
    assert carried is not None
    assert carried[0] == USER_ID
    assert carried[1]["refresh_token"] == NEW_TOKEN["refresh_token"]
    assert path.stat().st_mode & 0o777 == 0o600


def test_broken_file_is_ignored(tmp_path: Path) -> None:
    """A file that is not a provision is logged and left unused."""
    path = tmp_path / "provision.json"
    path.write_text('{"id": "short"}', encoding="utf-8")
    assert read_provision(path) is None
    path.write_text("not json", encoding="utf-8")
    assert read_provision(path) is None
    assert read_provision(tmp_path / "missing.json") is None
