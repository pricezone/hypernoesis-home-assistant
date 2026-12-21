"""Tests for the setup of HyperNoesis Voice."""

from datetime import timedelta
import time
from typing import Any

from aiohttp import ClientError
from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.hypernoesis.const import (
    CLIENT_ID,
    CONF_PIPELINE_CREATED,
    DOMAIN,
    ISSUE_NO_CREDITS,
    OAUTH_RESOURCE,
)
from homeassistant.components.assist_pipeline import (
    async_get_pipeline,
    async_get_pipelines,
    async_update_pipeline,
)
from homeassistant.components.assist_pipeline.pipeline import KEY_ASSIST_PIPELINE
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import MATCH_ALL, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component

from .conftest import API_URL, ME, TOKEN_URL, VOICES, calls

NEW_TOKEN = {
    "access_token": "access-2",
    "refresh_token": "refresh-2",
    "token_type": "Bearer",
    "expires_in": 3600,
}


def _our_pipelines(hass: HomeAssistant) -> list[Any]:
    return [
        pipeline
        for pipeline in async_get_pipelines(hass)
        if pipeline.conversation_engine == "conversation.hypernoesis"
    ]


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    assert await async_setup_component(hass, "homeassistant", {})
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


def _mock_token(aioclient_mock: AiohttpClientMocker) -> None:
    """Answer token refreshes; the access token lasts an hour."""
    aioclient_mock.post(TOKEN_URL, json=NEW_TOKEN)


async def _reload(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()


async def test_pipeline_created(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    """The first setup creates a pipeline and leaves the preferred one alone."""
    (pipeline,) = _our_pipelines(hass)
    assert pipeline.name == "HyperNoesis"
    assert pipeline.language == "en"
    assert pipeline.stt_engine == "stt.hypernoesis"
    assert pipeline.tts_engine == "tts.hypernoesis"
    assert pipeline.conversation_language == MATCH_ALL
    assert pipeline.prefer_local_intents is True
    assert async_get_pipeline(hass).id != pipeline.id
    assert setup_integration.data[CONF_PIPELINE_CREATED] is True


async def test_pipeline_greek(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_api: AiohttpClientMocker
) -> None:
    """The pipeline speaks the language of Home Assistant."""
    hass.config.language = "el"
    await _setup(hass, config_entry)

    (pipeline,) = _our_pipelines(hass)
    assert pipeline.language == "el"
    assert pipeline.stt_language == "el"
    assert pipeline.tts_language == "el"


async def test_pipeline_unsupported_language(
    hass: HomeAssistant, config_entry: MockConfigEntry, mock_api: AiohttpClientMocker
) -> None:
    """No pipeline is made for a language we do not speak."""
    hass.config.language = "fr"
    await _setup(hass, config_entry)

    assert config_entry.state is ConfigEntryState.LOADED
    assert _our_pipelines(hass) == []


async def test_pipeline_not_recreated(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    """A renamed or deleted pipeline stays that way."""
    (pipeline,) = _our_pipelines(hass)
    await async_update_pipeline(hass, pipeline, name="Mine")
    await _reload(hass, setup_integration)
    assert [pipeline.name for pipeline in _our_pipelines(hass)] == ["Mine"]

    store = hass.data[KEY_ASSIST_PIPELINE].pipeline_store
    await store.async_delete_item(pipeline.id)
    await _reload(hass, setup_integration)
    assert _our_pipelines(hass) == []


async def test_daily_refresh(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    setup_integration: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    """The account is checked once a day and the sensors follow it."""
    assert hass.states.get("sensor.hypernoesis_credits_left").state == "1234.5"
    assert hass.states.get("sensor.hypernoesis_credits_used_today").state == "12.0"
    assert len(calls(aioclient_mock, "get", f"{API_URL}/me")) == 1

    aioclient_mock.clear_requests()
    _mock_token(aioclient_mock)
    aioclient_mock.get(f"{API_URL}/me", json={**ME, "credits": 99, "usedToday": 40})
    freezer.tick(timedelta(hours=23))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert calls(aioclient_mock, "get", f"{API_URL}/me") == []

    freezer.tick(timedelta(hours=1, minutes=1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert len(calls(aioclient_mock, "get", f"{API_URL}/me")) == 1
    # The daily check also renews the refresh token, which lasts 30 days.
    assert len(calls(aioclient_mock, "post", TOKEN_URL)) == 1
    assert setup_integration.data["token"]["refresh_token"] == "refresh-2"
    assert hass.states.get("sensor.hypernoesis_credits_left").state == "99.0"
    assert hass.states.get("sensor.hypernoesis_credits_used_today").state == "40.0"


async def test_refresh_failure_keeps_voice_entities(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    setup_integration: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    """A failed daily check only makes the sensors unavailable."""
    aioclient_mock.clear_requests()
    _mock_token(aioclient_mock)
    aioclient_mock.get(f"{API_URL}/me", exc=ClientError())
    freezer.tick(timedelta(days=1, minutes=1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()

    assert setup_integration.state is ConfigEntryState.LOADED
    assert hass.states.get("sensor.hypernoesis_credits_left").state == (
        STATE_UNAVAILABLE
    )
    for entity_id in ("conversation.hypernoesis", "stt.hypernoesis", "tts.hypernoesis"):
        assert hass.states.get(entity_id).state != STATE_UNAVAILABLE


async def test_refresh_unauthorized_starts_reauth(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    setup_integration: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    """A rejected token found by the daily check asks to sign in again."""
    aioclient_mock.clear_requests()
    _mock_token(aioclient_mock)
    aioclient_mock.get(f"{API_URL}/me", status=401, json={"code": "error.unauthorized"})
    freezer.tick(timedelta(days=1, minutes=1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()

    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [flow["context"]["source"] for flow in flows] == ["reauth"]


@pytest.mark.parametrize("failing", ["me", "voices"])
async def test_setup_retry(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
    failing: str,
) -> None:
    """A network failure at setup is retried later."""
    responses = {"me": ME, "voices": VOICES}
    for path, body in responses.items():
        if path == failing:
            aioclient_mock.get(f"{API_URL}/{path}", exc=ClientError())
        else:
            aioclient_mock.get(f"{API_URL}/{path}", json=body)

    await _setup(hass, config_entry)

    assert config_entry.state is ConfigEntryState.SETUP_RETRY


@pytest.mark.parametrize("failing", ["me", "voices"])
async def test_setup_unauthorized(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
    failing: str,
) -> None:
    """A rejected token at setup asks to sign in again."""
    responses = {"me": ME, "voices": VOICES}
    for path, body in responses.items():
        if path == failing:
            aioclient_mock.get(
                f"{API_URL}/{path}", status=403, json={"code": "error.forbidden"}
            )
        else:
            aioclient_mock.get(f"{API_URL}/{path}", json=body)

    await _setup(hass, config_entry)

    assert config_entry.state is ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [flow["context"]["source"] for flow in flows] == ["reauth"]


@pytest.fixture
def expired_token(token: dict[str, Any]) -> dict[str, Any]:
    """Return a token that needs a refresh."""
    return {**token, "expires_at": time.time() - 60}


async def test_token_refresh(
    hass: HomeAssistant,
    expired_token: dict[str, Any],
    mock_api: AiohttpClientMocker,
    entry_options: dict[str, Any],
) -> None:
    """An expired token is refreshed as a public client with the resource."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="user-1",
        data={"auth_implementation": DOMAIN, "token": expired_token},
        options=entry_options,
    )
    _mock_token(mock_api)

    await _setup(hass, entry)

    assert entry.state is ConfigEntryState.LOADED
    (body,) = calls(mock_api, "post", TOKEN_URL)
    assert body == {
        "grant_type": "refresh_token",
        "refresh_token": "refresh-1",
        "client_id": CLIENT_ID,
        "resource": OAUTH_RESOURCE,
    }
    assert entry.data["token"]["access_token"] == "access-2"
    assert entry.data["token"]["refresh_token"] == "refresh-2"
    (_method, _url, _data, headers) = mock_api.mock_calls[-1]
    assert headers["Authorization"] == "Bearer access-2"


async def test_token_refresh_rejected(
    hass: HomeAssistant,
    expired_token: dict[str, Any],
    aioclient_mock: AiohttpClientMocker,
) -> None:
    """An invalid_grant answer asks the person to sign in again."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="user-1",
        data={"auth_implementation": DOMAIN, "token": expired_token},
    )
    aioclient_mock.post(TOKEN_URL, status=400, json={"error": "invalid_grant"})

    await _setup(hass, entry)

    assert entry.state is ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [flow["context"]["source"] for flow in flows] == ["reauth"]


async def test_token_refresh_server_error(
    hass: HomeAssistant,
    expired_token: dict[str, Any],
    aioclient_mock: AiohttpClientMocker,
) -> None:
    """A server error while refreshing is retried later."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="user-1",
        data={"auth_implementation": DOMAIN, "token": expired_token},
    )
    aioclient_mock.post(TOKEN_URL, status=503)

    await _setup(hass, entry)

    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_unload(hass: HomeAssistant, setup_integration: MockConfigEntry) -> None:
    """Unloading removes the entities and the repair issue."""
    ir.async_create_issue(
        hass,
        DOMAIN,
        ISSUE_NO_CREDITS,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_NO_CREDITS,
    )

    assert await hass.config_entries.async_unload(setup_integration.entry_id)
    await hass.async_block_till_done()

    assert setup_integration.state is ConfigEntryState.NOT_LOADED
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_NO_CREDITS) is None
    assert hass.states.get("conversation.hypernoesis").state == STATE_UNAVAILABLE
