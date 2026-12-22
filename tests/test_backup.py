"""Tests of the backup agent of a Home Control server."""

import asyncio
import base64
from collections.abc import AsyncIterator, Generator
import hashlib
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)
from yarl import URL

from custom_components.hypernoesis.const import CONF_HOME_CONTROL, DOMAIN
from homeassistant.components.backup import (
    DATA_MANAGER,
    AgentBackup,
    BackupAgentError,
    BackupNotFound,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from .conftest import API_URL, ME, USER_ID, calls

AGENT_ID = f"{DOMAIN}.{USER_ID}"
UPLOAD_URL = "https://storage.example/upload?signature=1"
DOWNLOAD_URL = "https://storage.example/download?signature=2"
CONTENT = b"encrypted backup bytes"
INSTANCE_ID = "instance-1"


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
def account_instance() -> str:
    """Return the Home Control instance /me names."""
    return INSTANCE_ID


@pytest.fixture
def entry_instance() -> str | None:
    """Return the Home Control instance the entry links; None for one's own."""
    return INSTANCE_ID


@pytest.fixture
def api(
    aioclient_mock: AiohttpClientMocker, backups_on: bool, account_instance: str
) -> AiohttpClientMocker:
    """Answer the account and its stored backups."""
    me = {**ME, "homeControl": {"instanceId": account_instance, "backups": backups_on}}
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
    hass: HomeAssistant,
    api: AiohttpClientMocker,
    config_entry: MockConfigEntry,
    entry_instance: str | None,
) -> Any:
    """Set up the integration and return its backup agent, if there is one."""
    assert await async_setup_component(hass, "homeassistant", {})
    assert await async_setup_component(hass, "backup", {})
    config_entry.add_to_hass(hass)
    if entry_instance is not None:
        hass.config_entries.async_update_entry(
            config_entry, data={**config_entry.data, CONF_HOME_CONTROL: entry_instance}
        )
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


@pytest.mark.parametrize(
    ("backups_on", "entry_instance", "account_instance"),
    [
        # Backups switched off.
        (False, INSTANCE_ID, INSTANCE_ID),
        # A Home Assistant of one's own, on an account with Home Control.
        (True, None, INSTANCE_ID),
        # A server the account no longer runs.
        (True, INSTANCE_ID, "instance-2"),
    ],
)
async def test_no_agent_but_on_the_accounts_home_control(agent: Any) -> None:
    """Only the account's current Home Control server, with backups on, has one."""
    assert agent is None


async def test_agent_outlives_a_reload(
    hass: HomeAssistant,
    agent: Any,
    api: AiohttpClientMocker,
    config_entry: MockConfigEntry,
) -> None:
    """A reload (options saved, setup retried) brings the agent back once loaded."""
    assert agent is not None

    async def slow_voices(method: str, url: URL, data: Any) -> Any:
        await asyncio.sleep(0.05)
        return AiohttpClientMockResponse(method, url, json={"voices": [{"id": "v"}]})

    api.clear_requests()
    api.get(
        f"{API_URL}/me",
        json={**ME, "homeControl": {"instanceId": INSTANCE_ID, "backups": True}},
    )
    api.get(f"{API_URL}/voices", side_effect=slow_voices)
    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.LOADED
    assert AGENT_ID in hass.data[DATA_MANAGER].backup_agents

    assert await hass.config_entries.async_unload(config_entry.entry_id)
    await hass.async_block_till_done()
    assert AGENT_ID not in hass.data[DATA_MANAGER].backup_agents


async def test_list_and_get(agent: Any) -> None:
    """Only well-formed stored backups are listed."""
    backups = await agent.async_list_backups()
    assert [backup.backup_id for backup in backups] == ["backup-1"]
    assert (await agent.async_get_backup("backup-1")).name == "Automatic backup"
    with pytest.raises(BackupNotFound):
        await agent.async_get_backup("backup-2")


async def test_upload(agent: Any, api: AiohttpClientMocker) -> None:
    """The bytes go to the given address with their MD5, then the upload is confirmed."""
    sent: list[bytes] = []

    async def receive(method: str, url: URL, data: Any) -> Any:
        # The session would read the body: read it here.
        sent.append(b"".join([chunk async for chunk in data]))
        return AiohttpClientMockResponse(method, url, status=200)

    api.post(f"{API_URL}/backups", json={"uploadUrl": UPLOAD_URL})
    api.put(UPLOAD_URL, side_effect=receive)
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
    assert sent == [CONTENT]
    assert progress[-1] == len(CONTENT)


async def test_upload_reads_the_backup_once(
    agent: Any, api: AiohttpClientMocker
) -> None:
    """Home Assistant encrypts afresh at each open: one read gives size and MD5."""
    opened: list[bytes] = []

    async def fresh_stream() -> AsyncIterator[bytes]:
        content = f"ciphertext with salt {len(opened)}".encode()
        opened.append(content)

        async def chunks() -> AsyncIterator[bytes]:
            yield content

        return chunks()

    sent: list[bytes] = []

    async def receive(method: str, url: URL, data: Any) -> Any:
        sent.append(b"".join([chunk async for chunk in data]))
        return AiohttpClientMockResponse(method, url, status=200)

    api.post(f"{API_URL}/backups", json={"uploadUrl": UPLOAD_URL})
    api.put(UPLOAD_URL, side_effect=receive)
    api.post(f"{API_URL}/backups/backup-1/complete", json={})
    await agent.async_upload_backup(
        open_stream=fresh_stream,
        backup=agent_backup(),
        on_progress=lambda **kwargs: None,
    )

    [content] = opened
    [request] = calls(api, "POST", f"{API_URL}/backups")
    assert request["size"] == request["metadata"]["size"] == len(content)
    assert request["md5"] == base64.b64encode(hashlib.md5(content).digest()).decode()
    assert sent == [content]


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
    with pytest.raises(BackupAgentError) as error:
        await agent.async_upload_backup(
            open_stream=open_stream,
            backup=agent_backup(),
            on_progress=lambda **kwargs: None,
        )
    assert calls(api, "POST", f"{API_URL}/backups/backup-1/complete") == []
    # The signed address stays out of the logs.
    assert "signature" not in str(error.value)
    assert "HTTP 400" in str(error.value)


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
