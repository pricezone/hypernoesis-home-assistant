"""Backups of a Home Control server, kept by HyperNoesis.

Home Assistant makes the backups, encrypted with the password HyperNoesis
gave the server (see provision.py); this agent only stores and fetches them,
through short-lived addresses the HyperNoesis API hands out. It exists for
the entry of a Home Control server (CONF_HOME_CONTROL) while /me names that
server as the account's and its backups are on, so a Home Assistant of one's
own never sees it.

A backup is read once, into a temporary file: the storage checks its MD5,
which must be known before it is sent, and Home Assistant encrypts a backup
afresh, with new random salts, each time its stream is opened.
"""

import base64
from collections.abc import AsyncIterator, Callable, Coroutine
import hashlib
import os
from pathlib import Path
import tempfile
from typing import IO, Any, Final, override

from aiohttp import ClientError, ClientResponseError, ClientTimeout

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
from .const import CONF_HOME_CONTROL, DOMAIN, SIGNAL_BACKUP_AGENTS

AGENT_NAME: Final = "HyperNoesis"
TRANSFER_TIMEOUT: Final = ClientTimeout(total=None, connect=30, sock_read=120)
# What HyperNoesis keeps of one backup.
MAX_BACKUP_BYTES: Final = 512 * 1024 * 1024
CHUNK_BYTES: Final = 1024 * 1024


async def async_get_backup_agents(
    hass: HomeAssistant, **kwargs: Any
) -> list[BackupAgent]:
    """Return an agent for each account whose Home Control backups are on."""
    return [
        HyperNoesisBackupAgent(hass, entry.unique_id, entry.runtime_data.client)
        for entry in hass.config_entries.async_loaded_entries(DOMAIN)
        if entry.unique_id is not None
        and entry.state is ConfigEntryState.LOADED
        and has_backups(entry)
    ]


def has_backups(entry: ConfigEntry) -> bool:
    """Return whether the entry is the account's Home Control, with backups on."""
    instance = entry.data.get(CONF_HOME_CONTROL)
    runtime = getattr(entry, "runtime_data", None)
    account = runtime.coordinator.data if runtime is not None else None
    return (
        instance is not None
        and account is not None
        and account.home_control_backups
        and account.home_control_instance == instance
    )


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
            raise BackupAgentError(
                f"Failed to download the backup: {_reason(err)}"
            ) from err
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
        path, size, md5 = await _async_spool(self._hass, open_stream)
        try:
            url = await self._client.backup_upload_url(
                backup.backup_id, size, md5, {**backup.as_dict(), "size": size}
            )
            response = await async_get_clientsession(self._hass).put(
                url,
                data=_read(self._hass, path, on_progress),
                headers={
                    "Content-Length": str(size),
                    "Content-MD5": md5,
                    "Content-Type": "application/x-tar",
                },
                timeout=TRANSFER_TIMEOUT,
            )
            response.raise_for_status()
            response.release()
            await self._client.backup_complete(backup.backup_id)
        except (HyperNoesisError, ClientError, TimeoutError) as err:
            raise BackupAgentError(
                f"Failed to upload the backup: {_reason(err)}"
            ) from err
        finally:
            await self._hass.async_add_executor_job(_remove, path)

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


def _reason(err: Exception) -> str:
    """Say why a transfer failed, without the signed address in the error."""
    if isinstance(err, ClientResponseError):
        return f"HTTP {err.status}"
    if isinstance(err, HyperNoesisError):
        return str(err)
    return type(err).__name__


async def _async_spool(
    hass: HomeAssistant,
    open_stream: Callable[[], Coroutine[Any, Any, AsyncIterator[bytes]]],
) -> tuple[Path, int, str]:
    """Write the backup once to a temporary file; return it, its size and MD5."""
    file, path = await hass.async_add_executor_job(_create_spool)
    digest = hashlib.md5()
    size = 0
    try:
        async for chunk in await open_stream():
            size += len(chunk)
            if size > MAX_BACKUP_BYTES:
                raise BackupAgentError("The backup is larger than HyperNoesis keeps")
            digest.update(chunk)
            await hass.async_add_executor_job(file.write, chunk)
        await hass.async_add_executor_job(file.close)
    except BaseException:
        await hass.async_add_executor_job(_discard, file, path)
        raise
    return path, size, base64.b64encode(digest.digest()).decode()


def _create_spool() -> tuple[IO[bytes], Path]:
    descriptor, name = tempfile.mkstemp(prefix="hypernoesis-backup-", suffix=".tar")
    return os.fdopen(descriptor, "wb"), Path(name)


def _discard(file: IO[bytes], path: Path) -> None:
    file.close()
    _remove(path)


def _remove(path: Path) -> None:
    path.unlink(missing_ok=True)


async def _read(
    hass: HomeAssistant, path: Path, on_progress: OnProgressCallback
) -> AsyncIterator[bytes]:
    """Read the spooled backup and report how many bytes were sent."""
    file = await hass.async_add_executor_job(path.open, "rb")
    sent = 0
    try:
        while chunk := await hass.async_add_executor_job(file.read, CHUNK_BYTES):
            sent += len(chunk)
            on_progress(bytes_uploaded=sent)
            yield chunk
    finally:
        await hass.async_add_executor_job(file.close)
