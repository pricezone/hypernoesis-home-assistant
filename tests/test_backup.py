"""Tests of the backup agent of a Home Control server."""

import base64
from collections.abc import AsyncIterator, Generator
import hashlib
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker
from yarl import URL

from custom_components.hypernoesis.const import DOMAIN
from homeassistant.components.backup import (
    DATA_MANAGER,
    AgentBackup,
    BackupAgentError,
    BackupNotFound,
)
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from .conftest import API_URL, ME, USER_ID, calls

AGENT_ID = f"{DOMAIN}.{USER_ID}"
UPLOAD_URL = "https://storage.example/upload?signature=1"
DOWNLOAD_URL = "https://storage.example/download?signature=2"
CONTENT = b"encrypted backup bytes"


def agent_backup(backup_id: str = "backup-1", *, protected: bool = True) -> AgentBackup:
    """Return the metadata Home Assistant gives the agent."""
    return AgentBackup(
        addons=[],
        backup_id=backup_id,
        date="2026-12-22T03:00:00+00:00",
        database_included=False,
        extra_metadata={},
        folders=[],
        homeassistant_included=True,
        homeassistant_version="2026.12.3",
        name="Automatic backup",
        protected=protected,
        size=len(CONTENT),
    )


@pytest.fixture(autouse=True)
def no_relay() -> Generator[MagicMock]:
    """Keep the relay connection out of these tests."""
    with patch("custom_components.hypernoesis.HyperNoesisRelay") as relay:
        yield relay


@pytest.fixture
def backups_on() -> bool:
    """Return whether /me says the Home Control backups are on."""
    return True


@pytest.fixture
def api(aioclient_mock: AiohttpClientMocker, backups_on: bool) -> AiohttpClientMocker:
    """Answer the account and its stored backups."""
    me = {**ME, "homeControl": {"backups": True}} if backups_on else ME
    aioclient_mock.get(f"{API_URL}/me", json=me)
    aioclient_mock.get(f"{API_URL}/voices", json={"voices": [{"id": "v"}]})
    aioclient_mock.get(
        f"{API_URL}/backups",
        json={
            "backups": [
                {"backupId": "backup-1", "metadata": agent_backup().as_dict()},
                {"backupId": "broken"},
            ]
        },
    )
    return aioclient_mock


@pytest.fixture
async def agent(
    hass: HomeAssistant, api: AiohttpClientMocker, config_entry: MockConfigEntry
) -> Any:
    """Set up the integration and return its backup agent, if there is one."""
    assert await async_setup_component(hass, "homeassistant", {})
    assert await async_setup_component(hass, "backup", {})
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    return hass.data[DATA_MANAGER].backup_agents.get(AGENT_ID)


async def stream() -> AsyncIterator[bytes]:
    """Yield the backup in two chunks."""
    yield CONTENT[:5]
    yield CONTENT[5:]


async def open_stream() -> AsyncIterator[bytes]:
    """Open the backup, as Home Assistant does for an agent."""
    return stream()


@pytest.mark.parametrize("backups_on", [False])
async def test_no_agent_without_home_control_backups(agent: Any) -> None:
    """A Home Assistant of one's own, or backups switched off: no agent."""
    assert agent is None


async def test_list_and_get(agent: Any) -> None:
    """Only well-formed stored backups are listed."""
    backups = await agent.async_list_backups()
    assert [backup.backup_id for backup in backups] == ["backup-1"]
    assert (await agent.async_get_backup("backup-1")).name == "Automatic backup"
    with pytest.raises(BackupNotFound):
        await agent.async_get_backup("backup-2")


async def test_upload(agent: Any, api: AiohttpClientMocker) -> None:
    """The bytes go to the given address with their MD5, then the upload is confirmed."""
    api.post(f"{API_URL}/backups", json={"uploadUrl": UPLOAD_URL})
    api.put(UPLOAD_URL, status=200)
    api.post(f"{API_URL}/backups/backup-1/complete", json={})
    progress: list[int] = []

    await agent.async_upload_backup(
        open_stream=open_stream,
        backup=agent_backup(),
        on_progress=lambda *, bytes_uploaded, **kwargs: progress.append(bytes_uploaded),
    )

    md5 = base64.b64encode(hashlib.md5(CONTENT).digest()).decode()
    [request] = calls(api, "POST", f"{API_URL}/backups")
    assert request["backupId"] == "backup-1"
    assert request["size"] == len(CONTENT)
    assert request["md5"] == md5
    assert request["metadata"]["protected"] is True
    [put] = [call for call in api.mock_calls if call[0].lower() == "put"]
    assert put[1] == URL(UPLOAD_URL)
    assert put[3]["Content-MD5"] == md5
    assert put[3]["Content-Length"] == str(len(CONTENT))
    assert len(calls(api, "POST", f"{API_URL}/backups/backup-1/complete")) == 1
    # The mock does not read the body: read it here, as the session would.
    assert b"".join([chunk async for chunk in put[2]]) == CONTENT
    assert progress[-1] == len(CONTENT)


async def test_upload_refuses_unencrypted(agent: Any, api: AiohttpClientMocker) -> None:
    """HyperNoesis keeps only encrypted backups."""
    with pytest.raises(BackupAgentError):
        await agent.async_upload_backup(
            open_stream=open_stream,
            backup=agent_backup(protected=False),
            on_progress=lambda **kwargs: None,
        )
    assert calls(api, "POST", f"{API_URL}/backups") == []


async def test_failed_upload_is_not_confirmed(
    agent: Any, api: AiohttpClientMocker
) -> None:
    """A refused upload is an agent error and is never marked complete."""
    api.post(f"{API_URL}/backups", json={"uploadUrl": UPLOAD_URL})
    api.put(UPLOAD_URL, status=400)
    with pytest.raises(BackupAgentError):
        await agent.async_upload_backup(
            open_stream=open_stream,
            backup=agent_backup(),
            on_progress=lambda **kwargs: None,
        )
    assert calls(api, "POST", f"{API_URL}/backups/backup-1/complete") == []


async def test_download(agent: Any, api: AiohttpClientMocker) -> None:
    """The bytes come from the address HyperNoesis gives."""
    api.get(f"{API_URL}/backups/backup-1", json={"downloadUrl": DOWNLOAD_URL})
    api.get(DOWNLOAD_URL, content=CONTENT)

    chunks = [chunk async for chunk in await agent.async_download_backup("backup-1")]
    assert b"".join(chunks) == CONTENT


async def test_refuses_a_plain_http_address(
    agent: Any, api: AiohttpClientMocker
) -> None:
    """An address that is not https is not used."""
    api.get(f"{API_URL}/backups/backup-1", json={"downloadUrl": "http://x/y"})
    with pytest.raises(BackupAgentError):
        await agent.async_download_backup("backup-1")


async def test_delete(agent: Any, api: AiohttpClientMocker) -> None:
    """A stored backup is deleted; an unknown one is not found."""
    api.delete(f"{API_URL}/backups/backup-1", json={})
    await agent.async_delete_backup("backup-1")
    assert len(calls(api, "DELETE", f"{API_URL}/backups/backup-1")) == 1
    with pytest.raises(BackupNotFound):
        await agent.async_delete_backup("backup-2")
