"""Backups of a Home Control server, kept by HyperNoesis.

Home Assistant makes the backups, encrypted with the password HyperNoesis
gave the server (see provision.py); this agent only stores and fetches them,
through short-lived addresses the HyperNoesis API hands out. It exists while
the account's Home Control backups are on (/me), so a Home Assistant of one's
own never sees it.
"""

import base64
from collections.abc import AsyncIterator, Callable, Coroutine
import hashlib
from typing import Any, Final, override

from aiohttp import ClientError, ClientTimeout

from homeassistant.components.backup import (
    AgentBackup,
    BackupAgent,
    BackupAgentError,
    BackupNotFound,
    OnProgressCallback,
)
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import (
    ChunkAsyncStreamIterator,
    async_get_clientsession,
)
from homeassistant.helpers.dispatcher import async_dispatcher_connect

from .api import HyperNoesisClient, HyperNoesisError, StoredBackup
from .const import DOMAIN, SIGNAL_BACKUP_AGENTS

AGENT_NAME: Final = "HyperNoesis"
TRANSFER_TIMEOUT: Final = ClientTimeout(total=None, connect=30, sock_read=120)


async def async_get_backup_agents(
    hass: HomeAssistant, **kwargs: Any
) -> list[BackupAgent]:
    """Return an agent for each account whose Home Control backups are on."""
    return [
        HyperNoesisBackupAgent(hass, entry.unique_id, entry.runtime_data.client)
        for entry in hass.config_entries.async_loaded_entries(DOMAIN)
        if entry.unique_id is not None
        and entry.state is ConfigEntryState.LOADED
        and _has_backups(entry)
    ]


def _has_backups(entry: ConfigEntry) -> bool:
    """Return whether /me said the account's Home Control backups are on."""
    runtime = getattr(entry, "runtime_data", None)
    account = runtime.coordinator.data if runtime is not None else None
    return account is not None and account.home_control_backups


@callback
def async_register_backup_agents_listener(
    hass: HomeAssistant,
    *,
    listener: Callable[[], None],
    **kwargs: Any,
) -> Callable[[], None]:
    """Call the listener when an account's backups come or go."""
    return async_dispatcher_connect(hass, SIGNAL_BACKUP_AGENTS, listener)


class HyperNoesisBackupAgent(BackupAgent):
    """Store the backups of a Home Control server with HyperNoesis."""

    domain = DOMAIN
    name = AGENT_NAME

    def __init__(
        self, hass: HomeAssistant, unique_id: str, client: HyperNoesisClient
    ) -> None:
        """Initialize the agent of one account."""
        super().__init__()
        self.unique_id = unique_id
        self._hass = hass
        self._client = client

    @override
    async def async_download_backup(
        self, backup_id: str, **kwargs: Any
    ) -> AsyncIterator[bytes]:
        """Return the bytes of a backup."""
        await self._async_find(backup_id)
        try:
            url = await self._client.backup_download_url(backup_id)
            response = await async_get_clientsession(self._hass).get(
                url, timeout=TRANSFER_TIMEOUT
            )
            response.raise_for_status()
        except (HyperNoesisError, ClientError, TimeoutError) as err:
            raise BackupAgentError(f"Failed to download the backup: {err}") from err
        return ChunkAsyncStreamIterator(response.content)

    @override
    async def async_upload_backup(
        self,
        *,
        open_stream: Callable[[], Coroutine[Any, Any, AsyncIterator[bytes]]],
        backup: AgentBackup,
        on_progress: OnProgressCallback,
        **kwargs: Any,
    ) -> None:
        """Send a backup; only encrypted ones are taken."""
        if not backup.protected:
            raise BackupAgentError("HyperNoesis keeps only encrypted backups")
        md5 = await _b64md5(open_stream, backup.size)
        try:
            url = await self._client.backup_upload_url(
                backup.backup_id, backup.size, md5, backup.as_dict()
            )
            stream = await open_stream()
            response = await async_get_clientsession(self._hass).put(
                url,
                data=_count(stream, on_progress),
                headers={
                    "Content-Length": str(backup.size),
                    "Content-MD5": md5,
                    "Content-Type": "application/x-tar",
                },
                timeout=TRANSFER_TIMEOUT,
            )
            response.raise_for_status()
            response.release()
            await self._client.backup_complete(backup.backup_id)
        except (HyperNoesisError, ClientError, TimeoutError) as err:
            raise BackupAgentError(f"Failed to upload the backup: {err}") from err

    @override
    async def async_delete_backup(self, backup_id: str, **kwargs: Any) -> None:
        """Delete a backup."""
        await self._async_find(backup_id)
        try:
            await self._client.backup_delete(backup_id)
        except HyperNoesisError as err:
            raise BackupAgentError(f"Failed to delete the backup: {err}") from err

    @override
    async def async_list_backups(self, **kwargs: Any) -> list[AgentBackup]:
        """Return the backups HyperNoesis keeps."""
        return [
            AgentBackup.from_dict(stored.metadata)
            for stored in await self._async_list()
        ]

    @override
    async def async_get_backup(self, backup_id: str, **kwargs: Any) -> AgentBackup:
        """Return one backup."""
        return AgentBackup.from_dict((await self._async_find(backup_id)).metadata)

    async def _async_list(self) -> list[StoredBackup]:
        try:
            return await self._client.backups()
        except HyperNoesisError as err:
            raise BackupAgentError(f"Failed to list the backups: {err}") from err

    async def _async_find(self, backup_id: str) -> StoredBackup:
        for stored in await self._async_list():
            if stored.backup_id == backup_id:
                return stored
        raise BackupNotFound(f"Backup {backup_id} not found")


async def _b64md5(
    open_stream: Callable[[], Coroutine[Any, Any, AsyncIterator[bytes]]], size: int
) -> str:
    """Return the base64 MD5 of the backup, which the storage checks."""
    digest = hashlib.md5()
    read = 0
    async for chunk in await open_stream():
        read += len(chunk)
        digest.update(chunk)
    if read != size:
        raise BackupAgentError(f"The backup has {read} bytes, not {size}")
    return base64.b64encode(digest.digest()).decode()


async def _count(
    stream: AsyncIterator[bytes], on_progress: OnProgressCallback
) -> AsyncIterator[bytes]:
    """Pass the bytes on and report how many were sent."""
    sent = 0
    async for chunk in stream:
        sent += len(chunk)
        on_progress(bytes_uploaded=sent)
        yield chunk
