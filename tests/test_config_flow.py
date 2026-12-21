"""Tests for the HyperNoesis Voice config flow."""

# The sign-in steps are adapted from Home Assistant's OAuth tests (Apache-2.0,
# see NOTICE).

from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from aiohttp import ClientError
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker
from pytest_homeassistant_custom_component.typing import ClientSessionGenerator

from custom_components.hypernoesis.const import (
    CLIENT_ID,
    CONF_AREA_HOMES,
    CONF_BASE_URL,
    CONF_INSTRUCTIONS,
    CONF_RELAY_STOPPED,
    CONF_REMOTE_CONTROL,
    CONF_VOICE,
    DOMAIN,
    OAUTH_RESOURCE,
    REMOTE_API_ID,
)
from custom_components.hypernoesis.remote import async_enable_remote_api
from homeassistant.config_entries import SOURCE_USER, ConfigFlowResult
from homeassistant.const import CONF_LLM_HASS_API
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import area_registry as ar
from homeassistant.setup import async_setup_component

from .conftest import AUTHORIZE_URL, BASE_URL, ME, TOKEN_URL, USER_ID, calls

REDIRECT_URI = "https://my.home-assistant.io/redirect/oauth"
REVOKE_URL = f"{BASE_URL}/api/auth/oauth2/revoke"
NEW_TOKEN = {
    "access_token": "access-2",
    "refresh_token": "refresh-2",
    "token_type": "Bearer",
    "expires_in": 3600,
    "scope": "assist offline_access",
}


@pytest.fixture(autouse=True)
async def setup_homeassistant(hass: HomeAssistant) -> None:
    """Set up the core integration that conversation needs."""
    assert await async_setup_component(hass, "homeassistant", {})


async def _sign_in(
    hass: HomeAssistant,
    result: ConfigFlowResult,
    hass_client_no_auth: ClientSessionGenerator,
    aioclient_mock: AiohttpClientMocker,
    me: dict[str, Any] | None = None,
    me_status: int = 200,
    authorize_url: str = AUTHORIZE_URL,
    token_url: str = TOKEN_URL,
) -> ConfigFlowResult:
    """Follow the external sign in and return the end of the flow."""
    assert result["type"] is FlowResultType.EXTERNAL_STEP
    url = urlsplit(result["url"])
    assert f"{url.scheme}://{url.netloc}{url.path}" == authorize_url
    query = parse_qs(url.query)

    client = await hass_client_no_auth()
    response = await client.get(
        f"/auth/external/callback?code=code-1&state={query['state'][0]}"
    )
    assert response.status == 200

    aioclient_mock.post(token_url, json=NEW_TOKEN)
    api_url = token_url.removesuffix("/api/auth/oauth2/token") + "/api/v1/assist"
    aioclient_mock.get(f"{api_url}/me", json=me or ME, status=me_status)
    return await hass.config_entries.flow.async_configure(result["flow_id"])


@pytest.mark.usefixtures("no_setup")
async def test_full_flow(
    hass: HomeAssistant,
    hass_client_no_auth: ClientSessionGenerator,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    """Signing in creates an entry for the account."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    query = parse_qs(urlsplit(result["url"]).query)
    assert query["response_type"] == ["code"]
    assert query["client_id"] == [CLIENT_ID]
    assert query["redirect_uri"] == [REDIRECT_URI]
    assert query["scope"] == ["assist offline_access"]
    assert query["resource"] == [OAUTH_RESOURCE]
    assert query["code_challenge_method"] == ["S256"]
    assert query["code_challenge"]

    result = await _sign_in(hass, result, hass_client_no_auth, aioclient_mock)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "HyperNoesis"
    assert result["result"].unique_id == USER_ID
    assert result["data"]["token"]["access_token"] == "access-2"
    assert CONF_BASE_URL not in result["data"]
    assert result["options"] == {CONF_LLM_HASS_API: ["assist"]}

    (body,) = calls(aioclient_mock, "post", TOKEN_URL)
    assert body["grant_type"] == "authorization_code"
    assert body["code"] == "code-1"
    assert body["redirect_uri"] == REDIRECT_URI
    assert body["client_id"] == CLIENT_ID
    assert body["resource"] == OAUTH_RESOURCE
    assert body["code_verifier"]
    assert "client_secret" not in body


async def test_new_verifier_for_each_flow(hass: HomeAssistant) -> None:
    """Every sign in uses its own PKCE challenge."""
    challenges = set()
    for _ in range(2):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        challenges.add(parse_qs(urlsplit(result["url"]).query)["code_challenge"][0])
    assert len(challenges) == 2


@pytest.mark.usefixtures("no_setup")
async def test_base_url_override(
    hass: HomeAssistant,
    hass_client_no_auth: ClientSessionGenerator,
    aioclient_mock: AiohttpClientMocker,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A developer can point the integration at another server."""
    monkeypatch.setenv("HYPERNOESIS_BASE_URL", "https://dev.example.com/")
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert parse_qs(urlsplit(result["url"]).query)["resource"] == [OAUTH_RESOURCE]

    result = await _sign_in(
        hass,
        result,
        hass_client_no_auth,
        aioclient_mock,
        authorize_url="https://dev.example.com/api/auth/oauth2/authorize",
        token_url="https://dev.example.com/api/auth/oauth2/token",
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_BASE_URL] == "https://dev.example.com"
    assert result["title"] == "HyperNoesis (dev.example.com)"


@pytest.mark.parametrize(
    "base_url",
    ["http://dev.example.com", "ftp://localhost", "not a url"],
)
async def test_base_url_override_must_be_secure(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, base_url: str
) -> None:
    """Another server must use https, unless it runs on this computer."""
    monkeypatch.setenv("HYPERNOESIS_BASE_URL", base_url)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "invalid_base_url"


@pytest.mark.usefixtures("no_setup")
async def test_base_url_override_local(
    hass: HomeAssistant,
    hass_client_no_auth: ClientSessionGenerator,
    aioclient_mock: AiohttpClientMocker,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A server on this computer may use plain http."""
    monkeypatch.setenv("HYPERNOESIS_BASE_URL", "http://localhost:3000")
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await _sign_in(
        hass,
        result,
        hass_client_no_auth,
        aioclient_mock,
        authorize_url="http://localhost:3000/api/auth/oauth2/authorize",
        token_url="http://localhost:3000/api/auth/oauth2/token",
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "HyperNoesis (localhost:3000)"


@pytest.mark.usefixtures("no_setup")
async def test_already_configured(
    hass: HomeAssistant,
    hass_client_no_auth: ClientSessionGenerator,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
) -> None:
    """The same account can be connected only once."""
    config_entry.add_to_hass(hass)
    aioclient_mock.post(REVOKE_URL)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await _sign_in(hass, result, hass_client_no_auth, aioclient_mock)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    # The new sign-in is not kept, so the server is asked to forget it.
    (body,) = calls(aioclient_mock, "post", REVOKE_URL)
    assert body == {
        "token": "refresh-2",
        "token_type_hint": "refresh_token",
        "client_id": CLIENT_ID,
    }
    assert config_entry.data["token"]["refresh_token"] == "refresh-1"


@pytest.mark.parametrize(
    ("status", "code", "reason"),
    [
        (401, "error.unauthorized", "invalid_auth"),
        (500, "error.internal", "cannot_connect"),
    ],
)
@pytest.mark.usefixtures("no_setup")
async def test_account_check_fails(
    hass: HomeAssistant,
    hass_client_no_auth: ClientSessionGenerator,
    aioclient_mock: AiohttpClientMocker,
    status: int,
    code: str,
    reason: str,
) -> None:
    """The flow stops when the account cannot be read."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await _sign_in(
        hass,
        result,
        hass_client_no_auth,
        aioclient_mock,
        me={"code": code},
        me_status=status,
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == reason


@pytest.mark.usefixtures("no_setup")
async def test_reauth(
    hass: HomeAssistant,
    hass_client_no_auth: ClientSessionGenerator,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
) -> None:
    """Signing in again with the same account stores the new token."""
    config_entry.add_to_hass(hass)
    result = await config_entry.start_reauth_flow(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reauth_confirm"

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    result = await _sign_in(hass, result, hass_client_no_auth, aioclient_mock)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert config_entry.data["token"]["access_token"] == "access-2"


@pytest.mark.usefixtures("no_setup")
async def test_reauth_wrong_account(
    hass: HomeAssistant,
    hass_client_no_auth: ClientSessionGenerator,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
) -> None:
    """Signing in again with another account is refused."""
    config_entry.add_to_hass(hass)
    result = await config_entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    other = {**ME, "user": {"id": "user-2", "name": "Someone else"}}
    # A failed revoke does not change the outcome.
    aioclient_mock.post(REVOKE_URL, exc=ClientError())
    result = await _sign_in(hass, result, hass_client_no_auth, aioclient_mock, me=other)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "wrong_account"
    assert config_entry.data["token"]["access_token"] == "access-1"
    assert len(calls(aioclient_mock, "post", REVOKE_URL)) == 1


@pytest.mark.usefixtures("no_setup")
async def test_reauth_keeps_base_url(
    hass: HomeAssistant,
    hass_client_no_auth: ClientSessionGenerator,
    aioclient_mock: AiohttpClientMocker,
    token: dict[str, Any],
) -> None:
    """Reauth signs in to the server the entry was made with."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=USER_ID,
        data={
            "auth_implementation": DOMAIN,
            "token": token,
            CONF_BASE_URL: "https://dev.example.com",
        },
    )
    entry.add_to_hass(hass)
    result = await entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    result = await _sign_in(
        hass,
        result,
        hass_client_no_auth,
        aioclient_mock,
        authorize_url="https://dev.example.com/api/auth/oauth2/authorize",
        token_url="https://dev.example.com/api/auth/oauth2/token",
    )

    assert result["reason"] == "reauth_successful"


async def test_options(hass: HomeAssistant, setup_integration: MockConfigEntry) -> None:
    """The options choose device control, instructions and the voice."""
    result = await hass.config_entries.options.async_init(setup_integration.entry_id)
    assert result["type"] is FlowResultType.FORM
    fields = {str(key): key for key in result["data_schema"].schema}
    assert set(fields) == {
        CONF_LLM_HASS_API,
        CONF_INSTRUCTIONS,
        CONF_VOICE,
        CONF_REMOTE_CONTROL,
    }
    assert fields[CONF_LLM_HASS_API].description == {"suggested_value": ["assist"]}
    # Off by default.
    assert fields[CONF_REMOTE_CONTROL].default() is False

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_LLM_HASS_API: ["assist"],
            CONF_INSTRUCTIONS: "Be brief.",
            CONF_VOICE: "voice-2",
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert setup_integration.options == {
        CONF_LLM_HASS_API: ["assist"],
        CONF_INSTRUCTIONS: "Be brief.",
        CONF_VOICE: "voice-2",
        CONF_REMOTE_CONTROL: False,
    }


async def test_options_no_device_control(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    """Clearing the LLM API turns device control off."""
    result = await hass.config_entries.options.async_init(setup_integration.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert setup_integration.options == {
        CONF_LLM_HASS_API: [],
        CONF_REMOTE_CONTROL: False,
    }


@pytest.mark.parametrize(
    "entry_options", [{CONF_LLM_HASS_API: ["assist"], CONF_VOICE: "voice-2"}]
)
async def test_options_keep_voice_when_not_loaded(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    """Without the voices to choose from, the saved voice stays."""
    config_entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    assert CONF_VOICE not in {str(key) for key in result["data_schema"].schema}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_INSTRUCTIONS: "Be brief."}
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert config_entry.options == {
        CONF_LLM_HASS_API: [],
        CONF_INSTRUCTIONS: "Be brief.",
        CONF_VOICE: "voice-2",
        CONF_REMOTE_CONTROL: False,
    }


@pytest.fixture
def no_relay() -> Any:
    """Keep the entry from connecting to the real relay after a reload."""
    with patch("custom_components.hypernoesis.HyperNoesisRelay.async_start"):
        yield


async def test_options_remote_control_homes(
    hass: HomeAssistant, setup_integration: MockConfigEntry, no_relay: None
) -> None:
    """Turning on control from /voice asks for the home of each room."""
    areas = ar.async_get(hass)
    kitchen = areas.async_create("Kitchen")
    garage = areas.async_create("Garage")
    attic = areas.async_create("Attic")

    result = await hass.config_entries.options.async_init(setup_integration.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_LLM_HASS_API: ["assist"], CONF_REMOTE_CONTROL: True}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "homes"
    fields = {str(key): key for key in result["data_schema"].schema}
    assert list(fields) == ["Attic", "Garage", "Kitchen"]
    assert fields["Garage"].default() == "Home"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"Attic": "Home", "Garage": " Εξοχικό ", "Kitchen": " "}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert setup_integration.options == {
        CONF_LLM_HASS_API: ["assist"],
        CONF_REMOTE_CONTROL: True,
        CONF_AREA_HOMES: {attic.id: "Home", garage.id: "Εξοχικό", kitchen.id: "Home"},
    }

    # The saved names are shown the next time; Greek homes are "Σπίτι".
    hass.config.language = "el"
    result = await hass.config_entries.options.async_init(setup_integration.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_REMOTE_CONTROL: True}
    )
    fields = {str(key): key for key in result["data_schema"].schema}
    assert fields["Garage"].default() == "Εξοχικό"
    areas.async_create("Cellar")
    result = await hass.config_entries.options.async_init(setup_integration.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_REMOTE_CONTROL: True}
    )
    fields = {str(key): key for key in result["data_schema"].schema}
    assert fields["Cellar"].default() == "Σπίτι"


@pytest.mark.parametrize(
    "entry_options",
    [
        {
            CONF_LLM_HASS_API: ["assist"],
            CONF_REMOTE_CONTROL: True,
            CONF_AREA_HOMES: {"garage": "Εξοχικό"},
            CONF_RELAY_STOPPED: "relay_replaced",
        }
    ],
)
async def test_options_remote_control_off(
    hass: HomeAssistant, setup_integration: MockConfigEntry, no_relay: None
) -> None:
    """Turning it off skips the homes and keeps their names for later."""
    ar.async_get(hass).async_create("Garage")

    result = await hass.config_entries.options.async_init(setup_integration.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_LLM_HASS_API: ["assist"], CONF_REMOTE_CONTROL: False}
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    # Saving clears a stop by the relay.
    assert setup_integration.options == {
        CONF_LLM_HASS_API: ["assist"],
        CONF_REMOTE_CONTROL: False,
        CONF_AREA_HOMES: {"garage": "Εξοχικό"},
    }


async def test_options_remote_control_without_rooms(
    hass: HomeAssistant, setup_integration: MockConfigEntry, no_relay: None
) -> None:
    """Without rooms there is no home to name."""
    result = await hass.config_entries.options.async_init(setup_integration.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_REMOTE_CONTROL: True}
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert setup_integration.options == {
        CONF_LLM_HASS_API: [],
        CONF_REMOTE_CONTROL: True,
    }


async def test_options_hide_the_remote_api(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    """The API of control from /voice is not offered to this agent."""
    async_enable_remote_api(hass, "another-entry", {})

    result = await hass.config_entries.options.async_init(setup_integration.entry_id)

    fields = {str(key): key for key in result["data_schema"].schema}
    selector = result["data_schema"].schema[fields[CONF_LLM_HASS_API]]
    offered = [option["value"] for option in selector.config["options"]]
    assert "assist" in offered
    assert REMOTE_API_ID not in offered
