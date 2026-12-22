"""Fixtures for the HyperNoesis Voice tests."""

from collections.abc import AsyncIterator, Generator
import json
from pathlib import Path
import time
from typing import Any
from unittest.mock import patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)
from yarl import URL

from custom_components.hypernoesis.const import DOMAIN, ISSUE_NO_CREDITS
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_LLM_HASS_API
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component

BASE_URL = "https://www.hypernoesis.ai"
API_URL = f"{BASE_URL}/api/v1/assist"
TOKEN_URL = f"{BASE_URL}/api/auth/oauth2/token"
AUTHORIZE_URL = f"{BASE_URL}/api/auth/oauth2/authorize"
USER_ID = "user-1"
ME = {
    "user": {"id": USER_ID, "name": "Test Person"},
    "credits": 1234.5,
    "dailyLimit": 500,
    "usedToday": 12,
}
NEW_TOKEN = {
    "access_token": "access-2",
    "refresh_token": "refresh-2",
    "token_type": "Bearer",
    "expires_in": 3600,
}
VOICES = {
    "voices": [{"id": "voice-1", "name": "Νοή"}, {"id": "voice-2", "name": "Ada"}]
}


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations: None) -> None:
    """Enable the integration in every test."""


@pytest.fixture(autouse=True)
def backups_dir(tmp_path: Path) -> Generator[Path]:
    """Keep the backups folder (the carried token) of each test apart."""
    path = tmp_path / "backups"
    with patch(
        "custom_components.hypernoesis.provision.backups_path", return_value=path
    ):
        yield path


@pytest.fixture(autouse=True)
def provision_path(tmp_path: Path) -> Generator[Path]:
    """Point the provision file at a test folder; no file unless a test writes it."""
    path = tmp_path / "provision.json"
    with patch("custom_components.hypernoesis.provision.PROVISION_PATH", path):
        yield path


@pytest.fixture(autouse=True)
def tts_cache_dir(tmp_path: Path) -> Generator[Path]:
    """Keep the speech cache of Home Assistant in a temporary folder."""
    with patch(
        "homeassistant.components.tts._init_tts_cache_dir", return_value=str(tmp_path)
    ):
        yield tmp_path


@pytest.fixture
def token() -> dict[str, Any]:
    """Return a stored token that is still valid."""
    return {
        "access_token": "access-1",
        "refresh_token": "refresh-1",
        "token_type": "Bearer",
        "expires_in": 3600,
        "expires_at": time.time() + 3600,
    }


@pytest.fixture
def entry_options() -> dict[str, Any]:
    """Return the options of the config entry."""
    return {CONF_LLM_HASS_API: ["assist"]}


@pytest.fixture
def config_entry(
    token: dict[str, Any], entry_options: dict[str, Any]
) -> MockConfigEntry:
    """Return the config entry of a connected account."""
    return MockConfigEntry(
        domain=DOMAIN,
        title="HyperNoesis",
        unique_id=USER_ID,
        data={"auth_implementation": DOMAIN, "token": token},
        options=entry_options,
    )


@pytest.fixture
def mock_api(aioclient_mock: AiohttpClientMocker) -> AiohttpClientMocker:
    """Answer the account and voice requests."""
    aioclient_mock.get(f"{API_URL}/me", json=ME)
    aioclient_mock.get(f"{API_URL}/voices", json=VOICES)
    return aioclient_mock


@pytest.fixture
async def setup_integration(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_api: AiohttpClientMocker
) -> MockConfigEntry:
    """Set up the integration with a connected account."""
    assert await async_setup_component(hass, "homeassistant", {})
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.LOADED
    return config_entry


@pytest.fixture
def no_setup() -> Generator[None]:
    """Keep the config flow from setting up the entry it creates."""
    with patch("custom_components.hypernoesis.async_setup_entry", return_value=True):
        yield


def no_credits_issue(hass: HomeAssistant) -> ir.IssueEntry | None:
    """Return the no-credits repair issue, if there is one."""
    return next(
        (
            issue
            for issue in ir.async_get(hass).issues.values()
            if issue.domain == DOMAIN and issue.translation_key == ISSUE_NO_CREDITS
        ),
        None,
    )


def calls(mocker: AiohttpClientMocker, method: str, url: str) -> list[Any]:
    """Return the data sent in the requests to one URL."""
    return [
        data
        for call_method, call_url, data, _headers in mocker.mock_calls
        if call_method.lower() == method.lower() and call_url == URL(url)
    ]


def sse(*events: dict[str, Any], done: bool = True) -> bytes:
    """Return a server-sent event stream.

    It ends with a done event, unless it has one or an error event already or
    done is False.
    """
    if done and not any(event["type"] in ("done", "error") for event in events):
        events = (*events, {"type": "done", "reason": "stop"})
    return b"".join(
        b"data: " + json.dumps(event, ensure_ascii=False).encode() + b"\n\n"
        for event in events
    )


class ChunkedStream:
    """A response body that arrives in the given chunks."""

    def __init__(self, chunks: list[bytes]) -> None:
        """Initialize the stream."""
        self._chunks = chunks

    async def iter_any(self) -> AsyncIterator[bytes]:
        """Yield the chunks."""
        for chunk in self._chunks:
            yield chunk


class ChunkedResponse(AiohttpClientMockResponse):
    """A mock response whose body arrives in chunks."""

    def __init__(self, method: str, url: URL, chunks: list[bytes]) -> None:
        """Initialize the response."""
        super().__init__(method, url, response=b"".join(chunks))
        self._chunks = chunks

    @property
    def content(self) -> ChunkedStream:  # type: ignore[override]
        """Return the body in its chunks."""
        return ChunkedStream(self._chunks)


class ResponseQueue:
    """Answer requests to one URL in turn and keep what was sent."""

    def __init__(self) -> None:
        """Initialize the queue."""
        self.responses: list[tuple[int, list[bytes]]] = []
        self.requests: list[Any] = []

    def add(self, body: bytes | list[bytes], status: int = 200) -> None:
        """Queue a response, optionally split in chunks."""
        self.responses.append((status, body if isinstance(body, list) else [body]))

    async def __call__(
        self, method: str, url: URL, data: Any
    ) -> AiohttpClientMockResponse:
        """Return the next response."""
        self.requests.append(data)
        status, chunks = self.responses.pop(0)
        if status != 200:
            return AiohttpClientMockResponse(
                method, url, status=status, response=chunks[0]
            )
        return ChunkedResponse(method, url, chunks)
