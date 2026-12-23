"""Tests of Alexa and Google Home through the relay."""

import asyncio
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from http import HTTPStatus
import json
import logging
from typing import Any
from unittest.mock import patch

import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)
from yarl import URL

from custom_components.hypernoesis.api import HyperNoesisClient
from custom_components.hypernoesis.const import CONF_REMOTE_CONTROL
from custom_components.hypernoesis.diagnostics import async_get_config_entry_diagnostics
from custom_components.hypernoesis.smarthome import (
    CODE_ERROR,
    HyperNoesisSmartHome,
    SmartHomeRequestError,
    alexa_store_key,
    async_may_expose,
    google_store_key,
)
from homeassistant.components.alexa import smart_home as alexa_smart_home
from homeassistant.components.homeassistant.const import DATA_EXPOSED_ENTITIES
from homeassistant.components.homeassistant.exposed_entities import (
    async_expose_entity,
    async_get_entity_settings,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_LLM_HASS_API
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.significant_change import create_checker
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from .conftest import API_URL, BASE_URL, ME, VOICES, calls
from .remote_home import (
    BACK_DOOR,
    BEDROOM_LIGHT,
    EXCLUDED,
    FRONT_LOCK,
    GARAGE_DOOR,
    GARAGE_HEATER,
    GARDEN_GATE,
    HOME_ALARM,
    KITCHEN_LIGHT,
    OPEN_GATE_SCRIPT,
    Home,
    add_entity,
    async_setup_home,
)

EVENTS_URL = f"{API_URL}/smarthome/alexa/events"
REPORT_URL = f"{API_URL}/smarthome/google/report"
SYNC_URL = f"{API_URL}/smarthome/google/sync"
PERSON = "person-1"
SKILL_DISABLED = {
    "payload": {
        "code": "SKILL_DISABLED_EXCEPTION",
        "description": "Nobody has the skill linked.",
    }
}
# Never listed or controlled, whatever the rules of /voice allow.
NEVER = (FRONT_LOCK, HOME_ALARM, GARAGE_DOOR, GARDEN_GATE, BACK_DOOR)


class Answers:
    """Answer the reports sent to one URL; the answer can change."""

    def __init__(self) -> None:
        """Answer that the report was taken."""
        self.status = HTTPStatus.ACCEPTED
        self.body: dict[str, Any] | None = None
        self.called = asyncio.Event()
        # Set, the answer waits until it is set.
        self.hold: asyncio.Event | None = None

    async def __call__(
        self, method: str, url: URL, data: Any
    ) -> AiohttpClientMockResponse:
        """Return the current answer."""
        self.called.set()
        if self.hold is not None:
            await self.hold.wait()
        return AiohttpClientMockResponse(
            method, url, status=self.status, json=self.body
        )


@pytest.fixture
def entry_options() -> dict[str, Any]:
    """Turn control from /voice on, which carries Alexa and Google Home."""
    return {CONF_LLM_HASS_API: ["assist"], CONF_REMOTE_CONTROL: True}


@pytest.fixture
def smart_home_links() -> dict[str, Any] | None:
    """Return what /me says about the links; None leaves the field out."""
    return None


@pytest.fixture
def mock_api(
    aioclient_mock: AiohttpClientMocker, smart_home_links: dict[str, Any] | None
) -> AiohttpClientMocker:
    """Answer the account and voice requests."""
    me = ME if smart_home_links is None else {**ME, "smartHome": smart_home_links}
    aioclient_mock.get(f"{API_URL}/me", json=me)
    aioclient_mock.get(f"{API_URL}/voices", json=VOICES)
    return aioclient_mock


@pytest.fixture
def answers(aioclient_mock: AiohttpClientMocker) -> dict[str, Answers]:
    """Answer the reports for Alexa and Google Home."""
    result = {url: Answers() for url in (EVENTS_URL, REPORT_URL, SYNC_URL)}
    for url, answer in result.items():
        aioclient_mock.post(url, side_effect=answer)
    return result


@pytest.fixture(autouse=True)
def no_relay_connection() -> Generator[None]:
    """Keep the relay from connecting; these tests call the smart home directly."""
    with patch("custom_components.hypernoesis.relay.HyperNoesisRelay.async_start"):
        yield


@pytest.fixture
async def home(hass: HomeAssistant) -> Home:
    """Set up the test home before the integration."""
    return await async_setup_home(hass)


@pytest.fixture
async def smarthome(
    hass: HomeAssistant,
    home: Home,
    answers: dict[str, Answers],
    setup_integration: MockConfigEntry,
) -> HyperNoesisSmartHome:
    """Return Alexa and Google Home of the entry."""
    smarthome = setup_integration.runtime_data.smarthome
    assert smarthome is not None
    return smarthome


def alexa_directive(
    namespace: str,
    name: str,
    entity_id: str | None = None,
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return an Alexa directive as Amazon sends it."""
    scope = {"type": "BearerToken", "token": "amazon-token"}
    directive: dict[str, Any] = {
        "header": {
            "namespace": namespace,
            "name": name,
            "messageId": "message-1",
            "correlationToken": "correlation-1",
            "payloadVersion": "3",
        },
        "payload": payload if payload is not None else {"scope": scope},
    }
    if entity_id is not None:
        directive["endpoint"] = {
            "scope": scope,
            "endpointId": entity_id.replace(".", "#"),
            "cookie": {},
        }
        directive["payload"] = payload or {}
    return {"directive": directive}


def google_request(
    intent: str, payload: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Return a Google request as Google sends it."""
    request_input: dict[str, Any] = {"intent": intent}
    if payload is not None:
        request_input["payload"] = payload
    return {"requestId": "request-1", "inputs": [request_input]}


def google_execute(*entity_ids: str, on: bool = True) -> dict[str, Any]:
    """Return an EXECUTE request that turns devices on or off."""
    return google_request(
        "action.devices.EXECUTE",
        {
            "commands": [
                {
                    "devices": [{"id": entity_id} for entity_id in entity_ids],
                    "execution": [
                        {
                            "command": "action.devices.commands.OnOff",
                            "params": {"on": on},
                        }
                    ],
                }
            ]
        },
    )


async def alexa(smarthome: HyperNoesisSmartHome, message: dict[str, Any]) -> Any:
    """Send an Alexa directive and return the answer."""
    result = await smarthome.async_handle("smarthome.alexa", {"message": message})
    return result["response"]


async def google(
    smarthome: HyperNoesisSmartHome, message: dict[str, Any], person: str = PERSON
) -> Any:
    """Send a Google request and return the answer."""
    result = await smarthome.async_handle(
        "smarthome.google", {"message": message, "agentUserId": person}
    )
    return result["response"]


async def discover(smarthome: HyperNoesisSmartHome) -> set[str]:
    """Return the endpoint ids of an Alexa discovery."""
    response = await alexa(smarthome, alexa_directive("Alexa.Discovery", "Discover"))
    assert response["event"]["header"]["name"] == "Discover.Response"
    return {
        endpoint["endpointId"] for endpoint in response["event"]["payload"]["endpoints"]
    }


async def sync(smarthome: HyperNoesisSmartHome, person: str = PERSON) -> Any:
    """Return the payload of a Google SYNC."""
    response = await google(smarthome, google_request("action.devices.SYNC"), person)
    return response["payload"]


async def link(smarthome: HyperNoesisSmartHome, *, alexa: bool, google: bool) -> None:
    """Tell the home which platforms are linked, as HyperNoesis does."""
    assert await smarthome.async_handle(
        "smarthome.links", {"alexa": alexa, "google": google}
    ) == {"ok": True}


def sent(aioclient_mock: AiohttpClientMocker, url: str) -> list[Any]:
    """Return the reports sent to a URL."""
    return calls(aioclient_mock, "POST", url)


async def wait(hass: HomeAssistant, seconds: float) -> None:
    """Let time pass for the timers of Home Assistant and the integration."""
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
    await hass.async_block_till_done()


@contextmanager
def held_token() -> Generator[tuple[asyncio.Event, asyncio.Event]]:
    """Hold the token of the Alexa reports; yield (asked, release)."""
    asked, release = asyncio.Event(), asyncio.Event()
    token = HyperNoesisClient.token

    async def held(self: HyperNoesisClient, refused: str | None = None) -> str:
        asked.set()
        await release.wait()
        return await token(self, refused)

    with patch.object(HyperNoesisClient, "token", new=held):
        yield asked, release


async def test_discovery_lists_only_safe_devices(
    hass: HomeAssistant, smarthome: HyperNoesisSmartHome
) -> None:
    """Alexa finds a light and a switch, never a lock, an alarm or a garage door."""
    endpoints = await discover(smarthome)

    assert {"light#kitchen_light", "switch#garage_heater"} <= endpoints
    for entity_id in (*EXCLUDED, BEDROOM_LIGHT):
        assert entity_id.replace(".", "#") not in endpoints


async def test_sync_lists_only_safe_devices(
    hass: HomeAssistant,
    smarthome: HyperNoesisSmartHome,
    hass_storage: dict[str, Any],
) -> None:
    """Google finds a light and a switch; the person becomes an agent user."""
    payload = await sync(smarthome)

    devices = {device["id"]: device for device in payload["devices"]}
    assert payload["agentUserId"] == PERSON
    assert {KITCHEN_LIGHT, GARAGE_HEATER} <= set(devices)
    for entity_id in (*EXCLUDED, BEDROOM_LIGHT):
        assert entity_id not in devices
    # Nobody linked Google Home yet, so the devices do not report their state.
    assert devices[KITCHEN_LIGHT]["willReportState"] is False
    stored = hass_storage[google_store_key(smarthome.entry.entry_id)]
    assert stored["data"] == {"agent_user_ids": [PERSON]}


async def test_never_list_holds_whatever_the_voice_rules(
    hass: HomeAssistant, smarthome: HyperNoesisSmartHome
) -> None:
    """Locks, alarms and garage doors stay out even if /voice allowed them."""
    with patch(
        "custom_components.hypernoesis.smarthome.async_is_allowed", return_value=True
    ):
        endpoints = await discover(smarthome)
        devices = {device["id"] for device in (await sync(smarthome))["devices"]}
        assert async_may_expose(hass, OPEN_GATE_SCRIPT)

    assert "light#kitchen_light" in endpoints
    for entity_id in NEVER:
        assert not async_may_expose(hass, entity_id)
        assert entity_id.replace(".", "#") not in endpoints
        assert entity_id not in devices


async def test_turn_on_through_both(
    hass: HomeAssistant, home: Home, smarthome: HyperNoesisSmartHome
) -> None:
    """A TurnOn of Alexa and an EXECUTE of Google reach the device."""
    response = await alexa(
        smarthome, alexa_directive("Alexa.PowerController", "TurnOn", KITCHEN_LIGHT)
    )
    await hass.async_block_till_done()
    assert response["event"]["header"]["name"] == "Response"
    assert response["event"]["header"]["correlationToken"] == "correlation-1"

    result = await google(smarthome, google_execute(GARAGE_HEATER))
    await hass.async_block_till_done()
    [command] = result["payload"]["commands"]
    assert command["ids"] == [GARAGE_HEATER]
    assert command["status"] == "SUCCESS"

    reached = {
        (domain, service, str(target)) for domain, service, target in home.calls()
    }
    assert {domain for domain, _, _ in reached} == {"light", "switch"}
    assert any(KITCHEN_LIGHT in target for _, service, target in reached)
    assert any(GARAGE_HEATER in target for _, service, target in reached)


async def test_devices_outside_the_rules_are_refused(
    hass: HomeAssistant, home: Home, smarthome: HyperNoesisSmartHome
) -> None:
    """Commands for other devices run nothing, also when Google names them."""
    for entity_id in (FRONT_LOCK, OPEN_GATE_SCRIPT, BEDROOM_LIGHT, GARAGE_DOOR):
        response = await alexa(
            smarthome, alexa_directive("Alexa.PowerController", "TurnOff", entity_id)
        )
        assert response["event"]["header"]["name"] == "ErrorResponse"
        assert response["event"]["payload"]["type"] == "NO_SUCH_ENDPOINT"

    result = await google(
        smarthome,
        google_execute(FRONT_LOCK, OPEN_GATE_SCRIPT, BEDROOM_LIGHT, KITCHEN_LIGHT),
    )
    await hass.async_block_till_done()
    commands = result["payload"]["commands"]
    assert [command["status"] for command in commands] == ["SUCCESS", "ERROR"]
    assert commands[0]["ids"] == [KITCHEN_LIGHT]
    assert {
        "ids": [FRONT_LOCK, OPEN_GATE_SCRIPT, BEDROOM_LIGHT],
        "status": "ERROR",
        "errorCode": "deviceNotFound",
    } in commands
    assert [target for _, _, target in home.calls()] in (
        [KITCHEN_LIGHT],
        [[KITCHEN_LIGHT]],
    )

    query = await google(
        smarthome,
        google_request(
            "action.devices.QUERY",
            {"devices": [{"id": FRONT_LOCK}, {"id": KITCHEN_LIGHT}]},
        ),
    )
    devices = query["payload"]["devices"]
    assert devices[FRONT_LOCK] == {
        "online": False,
        "status": "ERROR",
        "errorCode": "deviceNotFound",
    }
    assert devices[KITCHEN_LIGHT]["online"] is True
    assert "isLocked" not in str(query)


async def test_ids_in_another_case_are_refused(
    hass: HomeAssistant, home: Home, smarthome: HyperNoesisSmartHome
) -> None:
    """An id in another case reaches nothing and leaves no exposure setting."""
    # Onboarding exposes new devices to Assist, and an unknown id looks new.
    hass.data[DATA_EXPOSED_ENTITIES].async_set_expose_new_entities("conversation", True)
    hidden, shown = "light.Bedroom_light", "light.Kitchen_Light"
    assert hass.states.get(hidden) is not None
    assert hass.states.get(shown) is not None

    for entity_id in (hidden, shown):
        response = await alexa(
            smarthome, alexa_directive("Alexa.PowerController", "TurnOn", entity_id)
        )
        assert response["event"]["header"]["name"] == "ErrorResponse"
        assert response["event"]["payload"]["type"] == "NO_SUCH_ENDPOINT"
    result = await google(smarthome, google_execute(hidden, shown))
    assert result["payload"]["commands"] == [
        {"ids": [hidden, shown], "status": "ERROR", "errorCode": "deviceNotFound"}
    ]
    query = await google(
        smarthome,
        google_request(
            "action.devices.QUERY", {"devices": [{"id": hidden}, {"id": shown}]}
        ),
    )
    assert query["payload"]["devices"] == {
        entity_id: {"online": False, "status": "ERROR", "errorCode": "deviceNotFound"}
        for entity_id in (hidden, shown)
    }
    await hass.async_block_till_done()

    assert home.calls() == []
    for entity_id in (hidden, shown):
        assert not async_may_expose(hass, entity_id)
        with pytest.raises(HomeAssistantError):
            async_get_entity_settings(hass, entity_id)


async def test_alexa_tokens_stay_out(
    hass: HomeAssistant, smarthome: HyperNoesisSmartHome
) -> None:
    """Home Assistant's handler never gets a token, so none goes back out."""
    handle_message = alexa_smart_home.async_handle_message
    seen: list[Any] = []

    async def handle(*args: Any, **kwargs: Any) -> Any:
        seen.append(args[2])
        return await handle_message(*args, **kwargs)

    accept_grant = alexa_directive(
        "Alexa.Authorization",
        "AcceptGrant",
        payload={
            "grant": {"type": "OAuth2.AuthorizationCode", "code": "code-1"},
            "grantee": {"type": "BearerToken", "token": "amazon-token"},
        },
    )
    with patch.object(alexa_smart_home, "async_handle_message", new=handle):
        answers = [
            await alexa(smarthome, message)
            for message in (
                alexa_directive("Alexa.PowerController", "TurnOn", KITCHEN_LIGHT),
                alexa_directive("Alexa.PowerController", "TurnOn", FRONT_LOCK),
                alexa_directive("Alexa.Discovery", "Discover"),
                accept_grant,
            )
        ]

    assert len(seen) == 4
    for message in (*seen, *answers):
        assert "amazon-token" not in json.dumps(message)
        assert "code-1" not in json.dumps(message)
        assert '"scope"' not in json.dumps(message)
    # Home Assistant reads the code of an AcceptGrant, so it gets a stand-in.
    assert seen[3]["directive"]["payload"] == {
        "grant": {"type": "OAuth2.AuthorizationCode", "code": "redacted"}
    }
    assert answers[0]["event"]["header"]["name"] == "Response"
    assert answers[0]["event"]["endpoint"] == {
        "endpointId": "light#kitchen_light",
        "cookie": {},
    }
    assert answers[1]["event"]["payload"]["type"] == "NO_SUCH_ENDPOINT"
    assert answers[2]["event"]["payload"]["endpoints"]
    assert answers[3]["event"]["header"]["name"] == "AcceptGrant.Response"


@pytest.mark.parametrize(
    "message",
    [
        # Home Assistant's EXECUTE needs an execution for each command.
        google_request(
            "action.devices.EXECUTE",
            {"commands": [{"devices": [{"id": KITCHEN_LIGHT}]}]},
        ),
        google_request(
            "action.devices.EXECUTE",
            {
                "commands": [
                    {
                        "devices": [{"id": KITCHEN_LIGHT}],
                        "execution": [{"params": {"on": True}}],
                    }
                ]
            },
        ),
        google_request("action.devices.EXECUTE", {"commands": {"devices": []}}),
        google_request("action.devices.EXECUTE"),
        google_request("action.devices.QUERY", {"devices": [KITCHEN_LIGHT]}),
        google_request("action.devices.QUERY", {"devices": [{"id": 7}]}),
        google_request("action.devices.QUERY", {}),
        {"inputs": [{"intent": "action.devices.SYNC"}]},
        {
            "requestId": "request-1",
            "inputs": [
                {"intent": "action.devices.SYNC"},
                {"intent": "action.devices.SYNC"},
            ],
        },
    ],
)
async def test_malformed_google_requests_are_refused_quietly(
    hass: HomeAssistant,
    home: Home,
    smarthome: HyperNoesisSmartHome,
    caplog: pytest.LogCaptureFixture,
    message: dict[str, Any],
) -> None:
    """Home Assistant's handler never gets them, so it logs nothing of them."""
    caplog.set_level(logging.DEBUG)

    response = await google(smarthome, message)
    await hass.async_block_till_done()

    assert response == {
        "requestId": message.get("requestId"),
        "payload": {"errorCode": "protocolError"},
    }
    assert home.calls() == []
    assert [
        record
        for record in caplog.records
        if record.levelno > logging.DEBUG
        and record.name.startswith(
            ("homeassistant.components.google_assistant", "custom_components")
        )
    ] == []


@pytest.mark.parametrize(
    "intent", ["action.devices.DISCONNECT", "action.devices.IDENTIFY", "other"]
)
async def test_other_google_intents_are_refused(
    hass: HomeAssistant, smarthome: HyperNoesisSmartHome, intent: str
) -> None:
    """Only SYNC, QUERY and EXECUTE reach Home Assistant's handler."""
    await sync(smarthome)

    response = await google(smarthome, google_request(intent, {}))

    assert response == {
        "requestId": "request-1",
        "payload": {"errorCode": "protocolError"},
    }
    await link(smarthome, alexa=False, google=True)
    assert smarthome.google.async_get_agent_users() == (PERSON,)


@pytest.mark.parametrize(
    ("method", "params"),
    [
        ("smarthome.alexa", {}),
        ("smarthome.alexa", {"message": {"directive": {}}}),
        ("smarthome.alexa", {"message": "Discover"}),
        ("smarthome.google", {"message": google_request("action.devices.SYNC")}),
        ("smarthome.google", {"message": {"inputs": []}, "agentUserId": ""}),
        ("smarthome.links", {"alexa": True}),
        ("smarthome.links", {"alexa": "yes", "google": False}),
    ],
)
async def test_malformed_requests(
    hass: HomeAssistant,
    smarthome: HyperNoesisSmartHome,
    method: str,
    params: dict[str, Any],
) -> None:
    """A malformed request is refused with the code the platform reads."""
    with pytest.raises(SmartHomeRequestError) as err:
        await smarthome.async_handle(method, params)
    assert err.value.code == CODE_ERROR


@pytest.mark.parametrize(
    ("alexa_linked", "google_linked"),
    [(True, True), (True, False), (False, True), (False, False)],
)
async def test_state_change_reported_for_linked_platforms(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    smarthome: HyperNoesisSmartHome,
    alexa_linked: bool,
    google_linked: bool,
) -> None:
    """A state change sends one ChangeReport and one report, if linked."""
    await link(smarthome, alexa=alexa_linked, google=google_linked)
    await discover(smarthome)
    payload = await sync(smarthome)
    assert all(
        device["willReportState"] is google_linked for device in payload["devices"]
    )
    # Google first reports every state once, a minute after reporting starts.
    await wait(hass, 61)
    initial = sent(aioclient_mock, REPORT_URL)
    assert len(initial) == (1 if google_linked else 0)

    hass.states.async_set(KITCHEN_LIGHT, "on", {"friendly_name": "Kitchen light"})
    await hass.async_block_till_done()
    await wait(hass, 2)

    change_reports = sent(aioclient_mock, EVENTS_URL)
    state_reports = sent(aioclient_mock, REPORT_URL)[len(initial) :]
    assert len(change_reports) == (1 if alexa_linked else 0)
    assert len(state_reports) == (1 if google_linked else 0)
    assert sent(aioclient_mock, SYNC_URL) == []
    if alexa_linked:
        event = change_reports[0]["event"]
        assert event["header"]["namespace"] == "Alexa"
        assert event["header"]["name"] == "ChangeReport"
        assert event["endpoint"]["endpointId"] == "light#kitchen_light"
        assert event["endpoint"]["scope"] == {
            "type": "BearerToken",
            "token": "access-1",
        }
        properties = event["payload"]["change"]["properties"]
        assert {"namespace": "Alexa.PowerController", "name": "powerState"} in [
            {"namespace": prop["namespace"], "name": prop["name"]}
            for prop in properties
        ]
        headers = next(
            headers
            for method, url, _, headers in aioclient_mock.mock_calls
            if method.lower() == "post" and url == URL(EVENTS_URL)
        )
        assert headers["Authorization"] == "Bearer access-1"
    if google_linked:
        assert state_reports[0] == {
            "agentUserId": PERSON,
            "eventId": None,
            "payload": {
                "devices": {
                    "states": {
                        KITCHEN_LIGHT: {"on": True, "online": True},
                    }
                }
            },
        }


async def test_unlinking_stops_the_reports(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    smarthome: HyperNoesisSmartHome,
) -> None:
    """After the links go off, a state change reaches neither platform."""
    await link(smarthome, alexa=True, google=True)
    await discover(smarthome)
    await sync(smarthome)
    await wait(hass, 61)
    before = len(sent(aioclient_mock, REPORT_URL))
    assert smarthome.alexa.is_reporting_states
    assert smarthome.google.is_reporting_state

    await link(smarthome, alexa=False, google=False)
    hass.states.async_set(KITCHEN_LIGHT, "on", {"friendly_name": "Kitchen light"})
    await hass.async_block_till_done()
    await wait(hass, 2)

    assert not smarthome.alexa.is_reporting_states
    assert not smarthome.google.is_reporting_state
    assert sent(aioclient_mock, EVENTS_URL) == []
    assert len(sent(aioclient_mock, REPORT_URL)) == before


async def test_forbidden_and_hidden_devices_are_never_reported(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    smarthome: HyperNoesisSmartHome,
) -> None:
    """A lock, a garage door or a hidden light reach no report, whatever /voice allows."""
    forbidden = ((FRONT_LOCK, "unlocked"), (GARAGE_DOOR, "open"), (BEDROOM_LIGHT, "on"))
    with patch(
        "custom_components.hypernoesis.smarthome.async_is_allowed", return_value=True
    ):
        await link(smarthome, alexa=True, google=True)
        await discover(smarthome)
        await sync(smarthome)
        await wait(hass, 61)
        [first] = sent(aioclient_mock, REPORT_URL)
        # The kitchen light changes last, to show that the reports work.
        for entity_id, new_state in (*forbidden, (KITCHEN_LIGHT, "on")):
            old_state = hass.states.get(entity_id)
            assert old_state is not None
            hass.states.async_set(entity_id, new_state, old_state.attributes)
            await hass.async_block_till_done()
        await wait(hass, 2)

    first_states = first["payload"]["devices"]["states"]
    assert KITCHEN_LIGHT in first_states
    change_reports = sent(aioclient_mock, EVENTS_URL)
    assert [report["event"]["endpoint"]["endpointId"] for report in change_reports] == [
        "light#kitchen_light"
    ]
    [state_report] = sent(aioclient_mock, REPORT_URL)[1:]
    assert list(state_report["payload"]["devices"]["states"]) == [KITCHEN_LIGHT]
    for entity_id, _ in forbidden:
        assert entity_id not in first_states
        assert entity_id.split(".")[1] not in str(change_reports)


async def test_google_report_leaves_out_a_device_hidden_meanwhile(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    smarthome: HyperNoesisSmartHome,
) -> None:
    """A device hidden before Home Assistant's batch goes out is left out of it."""
    await link(smarthome, alexa=False, google=True)
    await sync(smarthome)
    await wait(hass, 61)
    first = len(sent(aioclient_mock, REPORT_URL))

    hass.states.async_set(KITCHEN_LIGHT, "on", {"friendly_name": "Kitchen light"})
    heater = hass.states.get(GARAGE_HEATER)
    assert heater is not None
    hass.states.async_set(GARAGE_HEATER, "on", heater.attributes)
    await hass.async_block_till_done()
    async_expose_entity(hass, "conversation", KITCHEN_LIGHT, False)
    await hass.async_block_till_done()
    await wait(hass, 2)

    later = sent(aioclient_mock, REPORT_URL)[first:]
    assert [report["payload"]["devices"] for report in later] == [
        {"states": {GARAGE_HEATER: {"on": True, "online": True}}}
    ]

    # Reports Home Assistant hands over are checked too, notifications included.
    states = {KITCHEN_LIGHT: {"on": True}, GARAGE_HEATER: {"on": False}}
    notifications = {FRONT_LOCK: {"LockUnlock": {"priority": 0}}}
    status = await smarthome.google.async_report_state(
        {"devices": {"states": states, "notifications": notifications}},
        PERSON,
        "event-1",
    )
    assert status == HTTPStatus.OK
    assert sent(aioclient_mock, REPORT_URL)[-1] == {
        "agentUserId": PERSON,
        "eventId": "event-1",
        "payload": {"devices": {"states": {GARAGE_HEATER: {"on": False}}}},
    }
    count = len(sent(aioclient_mock, REPORT_URL))
    status = await smarthome.google.async_report_state(
        {"devices": {"states": {BEDROOM_LIGHT: {"on": True}}}}, PERSON
    )
    assert status == HTTPStatus.OK
    assert len(sent(aioclient_mock, REPORT_URL)) == count
    # Google is asked to sync after the change of exposure.
    await wait(hass, 16)


@pytest.mark.parametrize("report", ["ChangeReport", "AddOrUpdateReport"])
@pytest.mark.parametrize("meanwhile", ["hidden", "stopped"])
async def test_alexa_report_checks_again_after_its_token(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    smarthome: HyperNoesisSmartHome,
    report: str,
    meanwhile: str,
) -> None:
    """A device hidden, or the entry stopped, while a report waits for its token."""
    await link(smarthome, alexa=True, google=False)
    await discover(smarthome)
    entity_id = KITCHEN_LIGHT if report == "ChangeReport" else BEDROOM_LIGHT

    with held_token() as (asked, release):
        if report == "ChangeReport":
            hass.states.async_set(
                KITCHEN_LIGHT, "on", {"friendly_name": "Kitchen light"}
            )
        else:
            async_expose_entity(hass, "conversation", BEDROOM_LIGHT, True)
            async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=3))
        async with asyncio.timeout(5):
            await asked.wait()
        if meanwhile == "hidden":
            async_expose_entity(hass, "conversation", entity_id, False)
        else:
            await smarthome.async_stop()
        release.set()
        await hass.async_block_till_done()
        await wait(hass, 3)

    events = [call["event"] for call in sent(aioclient_mock, EVENTS_URL)]
    assert [event for event in events if event["header"]["name"] == report] == []
    if meanwhile == "stopped":
        assert events == []


async def test_unlinking_google_cancels_a_planned_sync(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    smarthome: HyperNoesisSmartHome,
) -> None:
    """A sync Home Assistant planned before the unlink never goes out."""
    await link(smarthome, alexa=False, google=True)
    await sync(smarthome)
    # Home Assistant asks Google to sync 15 seconds after a change.
    smarthome.google.async_schedule_google_sync_all()

    await link(smarthome, alexa=False, google=False)
    await wait(hass, 16)

    assert sent(aioclient_mock, SYNC_URL) == []


@pytest.mark.parametrize(
    "body", [SKILL_DISABLED, {"payload": {"code": "SKILL_DISABLED_EXCEPTION"}}]
)
async def test_skill_disabled_stops_alexa_reports(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    answers: dict[str, Answers],
    smarthome: HyperNoesisSmartHome,
    body: dict[str, Any],
) -> None:
    """Amazon's SKILL_DISABLED_EXCEPTION stops the reports until a new directive."""
    await link(smarthome, alexa=True, google=False)
    await discover(smarthome)
    answers[EVENTS_URL].status = HTTPStatus.FORBIDDEN
    answers[EVENTS_URL].body = body

    hass.states.async_set(KITCHEN_LIGHT, "on", {"friendly_name": "Kitchen light"})
    await hass.async_block_till_done()
    assert len(sent(aioclient_mock, EVENTS_URL)) == 1
    assert not smarthome.alexa.is_reporting_states
    assert not smarthome.alexa.authorized

    hass.states.async_set(KITCHEN_LIGHT, "off", {"friendly_name": "Kitchen light"})
    await hass.async_block_till_done()
    assert len(sent(aioclient_mock, EVENTS_URL)) == 1

    # Someone linked again: Alexa sends a directive, and the reports restart.
    answers[EVENTS_URL].status = HTTPStatus.ACCEPTED
    answers[EVENTS_URL].body = None
    await discover(smarthome)
    assert smarthome.alexa.is_reporting_states
    hass.states.async_set(KITCHEN_LIGHT, "on", {"friendly_name": "Kitchen light"})
    await hass.async_block_till_done()
    assert len(sent(aioclient_mock, EVENTS_URL)) == 2


async def test_other_alexa_refusals_keep_reporting(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    answers: dict[str, Answers],
    smarthome: HyperNoesisSmartHome,
) -> None:
    """Any other refusal is logged, and the next change is reported again."""
    await link(smarthome, alexa=True, google=False)
    await discover(smarthome)
    answers[EVENTS_URL].status = HTTPStatus.BAD_GATEWAY
    answers[EVENTS_URL].body = {"code": "smarthome.upstream"}

    hass.states.async_set(KITCHEN_LIGHT, "on", {"friendly_name": "Kitchen light"})
    await hass.async_block_till_done()
    hass.states.async_set(KITCHEN_LIGHT, "off", {"friendly_name": "Kitchen light"})
    await hass.async_block_till_done()

    assert len(sent(aioclient_mock, EVENTS_URL)) == 2
    assert smarthome.alexa.is_reporting_states


async def test_not_linked_agent_user_is_forgotten(
    hass: HomeAssistant,
    answers: dict[str, Answers],
    smarthome: HyperNoesisSmartHome,
) -> None:
    """HyperNoesis's notLinked forgets the agent user; a bare 404 does not."""
    await link(smarthome, alexa=False, google=True)
    await sync(smarthome, "person-1")
    await sync(smarthome, "person-2")
    message = {"devices": {"states": {KITCHEN_LIGHT: {"on": True}}}}

    answers[REPORT_URL].status = HTTPStatus.NOT_FOUND
    answers[REPORT_URL].body = None
    status = await smarthome.google.async_report_state(message, "person-2")
    assert status == HTTPStatus.BAD_GATEWAY
    assert smarthome.google.async_get_agent_users() == ("person-1", "person-2")

    answers[REPORT_URL].body = {"code": "smarthome.notLinked"}
    status = await smarthome.google.async_report_state(message, "person-2")
    assert status == HTTPStatus.NOT_FOUND
    assert smarthome.google.async_get_agent_users() == ("person-1",)

    answers[SYNC_URL].status = HTTPStatus.NOT_FOUND
    answers[SYNC_URL].body = {"code": "smarthome.notLinked"}
    await smarthome.google.async_sync_entities("person-1")
    assert smarthome.google.async_get_agent_users() == ()


async def test_device_changes_reach_both(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    smarthome: HyperNoesisSmartHome,
) -> None:
    """Exposing a device adds it; a lock never; hiding one deletes it."""
    await link(smarthome, alexa=True, google=True)
    await discover(smarthome)
    await sync(smarthome)
    await wait(hass, 61)

    add_entity(hass, "lock.shed_lock", "Shed lock", "locked")
    async_expose_entity(hass, "conversation", BEDROOM_LIGHT, True)
    await hass.async_block_till_done()
    await wait(hass, 3)

    events = [call["event"] for call in sent(aioclient_mock, EVENTS_URL)]
    added = [
        event for event in events if event["header"]["name"] == "AddOrUpdateReport"
    ]
    assert len(added) == 1
    assert [
        endpoint["endpointId"] for endpoint in added[0]["payload"]["endpoints"]
    ] == ["light#bedroom_light"]
    # Google is asked to sync after Home Assistant's own pause.
    await wait(hass, 16)
    assert sent(aioclient_mock, SYNC_URL) == [{"agentUserId": PERSON}]

    async_expose_entity(hass, "conversation", KITCHEN_LIGHT, False)
    await hass.async_block_till_done()
    await wait(hass, 3)
    events = [call["event"] for call in sent(aioclient_mock, EVENTS_URL)]
    deleted = [event for event in events if event["header"]["name"] == "DeleteReport"]
    assert [
        endpoint["endpointId"] for endpoint in deleted[0]["payload"]["endpoints"]
    ] == ["light#kitchen_light"]
    assert "shed_lock" not in str(events)
    await wait(hass, 16)
    assert len(sent(aioclient_mock, SYNC_URL)) == 2


@pytest.mark.parametrize(
    ("smart_home_links", "alexa_linked", "google_linked"),
    [
        (None, False, False),
        ({}, False, False),
        ({"alexa": True, "google": False}, True, False),
        ({"alexa": True, "google": True}, True, True),
        ({"alexa": "yes", "google": 1}, False, False),
    ],
)
async def test_links_read_from_me(
    hass: HomeAssistant,
    smarthome: HyperNoesisSmartHome,
    alexa_linked: bool,
    google_linked: bool,
) -> None:
    """The links come from /me at setup; a missing field means none."""
    assert smarthome.alexa.linked is alexa_linked
    assert smarthome.google.linked is google_linked
    assert smarthome.google.is_reporting_state is google_linked


async def test_links_follow_a_fresh_account(
    hass: HomeAssistant,
    smarthome: HyperNoesisSmartHome,
    setup_integration: MockConfigEntry,
) -> None:
    """A later /me changes the links."""
    coordinator = setup_integration.runtime_data.coordinator
    coordinator.async_set_updated_data(
        replace(coordinator.data, smart_home_alexa=True, smart_home_google=True)
    )
    await hass.async_block_till_done()

    assert smarthome.alexa.linked
    assert smarthome.google.linked


async def test_unload_and_remove(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    smarthome: HyperNoesisSmartHome,
    setup_integration: MockConfigEntry,
    hass_storage: dict[str, Any],
) -> None:
    """Unloading stops the reports; removing the entry deletes its stores."""
    await link(smarthome, alexa=True, google=True)
    await discover(smarthome)
    await sync(smarthome)
    await wait(hass, 2)
    assert google_store_key(setup_integration.entry_id) in hass_storage
    diagnostics = await async_get_config_entry_diagnostics(hass, setup_integration)
    assert diagnostics["remote_control"]["smart_home"] == {
        "alexa": {"linked": True, "authorized": True, "reporting": True},
        "google": {"linked": True, "reporting": True, "agent_users": 1},
    }
    assert PERSON not in str(diagnostics)

    assert await hass.config_entries.async_unload(setup_integration.entry_id)
    assert not smarthome.alexa.is_reporting_states
    assert not smarthome.google.is_reporting_state
    hass.states.async_set(KITCHEN_LIGHT, "on", {"friendly_name": "Kitchen light"})
    await hass.async_block_till_done()
    await wait(hass, 61)
    assert sent(aioclient_mock, EVENTS_URL) == []
    assert sent(aioclient_mock, REPORT_URL) == []

    aioclient_mock.post(f"{BASE_URL}/api/auth/oauth2/revoke")
    await hass.config_entries.async_remove(setup_integration.entry_id)
    await hass.async_block_till_done()
    assert alexa_store_key(setup_integration.entry_id) not in hass_storage
    assert google_store_key(setup_integration.entry_id) not in hass_storage


async def test_unload_cancels_what_is_pending(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    smarthome: HyperNoesisSmartHome,
    setup_integration: MockConfigEntry,
) -> None:
    """After an unload nothing goes out: no Google sync it had planned, no report."""
    await link(smarthome, alexa=True, google=True)
    await discover(smarthome)
    await sync(smarthome)
    # Home Assistant asks Google to sync 15 seconds after a change.
    smarthome.google.async_schedule_google_sync_all()

    assert await hass.config_entries.async_unload(setup_integration.entry_id)
    await wait(hass, 61)

    assert not smarthome.google.linked
    assert smarthome.google.async_get_agent_users() == ()
    status = await smarthome.google.async_report_state(
        {"devices": {"states": {KITCHEN_LIGHT: {"on": True}}}}, PERSON
    )
    assert status == HTTPStatus.SERVICE_UNAVAILABLE
    await smarthome.async_set_links(True, True)
    await smarthome.alexa.async_enable_proactive_mode()
    assert not smarthome.alexa.is_reporting_states
    assert not smarthome.google.is_reporting_state
    hass.states.async_set(KITCHEN_LIGHT, "on", {"friendly_name": "Kitchen light"})
    await hass.async_block_till_done()
    await wait(hass, 61)
    assert sent(aioclient_mock, SYNC_URL) == []
    assert sent(aioclient_mock, REPORT_URL) == []
    assert sent(aioclient_mock, EVENTS_URL) == []


async def test_unload_during_the_first_google_report(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    answers: dict[str, Answers],
    smarthome: HyperNoesisSmartHome,
    setup_integration: MockConfigEntry,
) -> None:
    """An unload while the first report is on its way leaves nothing reporting.

    Home Assistant 2026.8 starts its state listener after that report even
    when report state was turned off meanwhile.
    """
    await link(smarthome, alexa=False, google=True)
    await sync(smarthome)
    answers[REPORT_URL].hold = hold = asyncio.Event()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    async with asyncio.timeout(5):
        await answers[REPORT_URL].called.wait()

    assert await hass.config_entries.async_unload(setup_integration.entry_id)
    hold.set()
    await hass.async_block_till_done()
    hass.states.async_set(KITCHEN_LIGHT, "on", {"friendly_name": "Kitchen light"})
    await hass.async_block_till_done()
    await wait(hass, 2)

    assert len(sent(aioclient_mock, REPORT_URL)) == 1


@pytest.mark.parametrize("stop", ["unlink", "unload"])
async def test_alexa_reports_stay_off_when_stopped_while_starting(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    smarthome: HyperNoesisSmartHome,
    stop: str,
) -> None:
    """An unlink or an unload while the reports start leaves them off."""
    await discover(smarthome)
    started, proceed = asyncio.Event(), asyncio.Event()

    async def slow_create_checker(*args: Any) -> Any:
        started.set()
        await proceed.wait()
        return await create_checker(*args)

    with patch(
        "custom_components.hypernoesis.smarthome.create_checker",
        new=slow_create_checker,
    ):
        starting = hass.async_create_task(smarthome.alexa.async_set_linked(True))
        async with asyncio.timeout(5):
            await started.wait()
        if stop == "unlink":
            await smarthome.alexa.async_set_linked(False)
        else:
            stopping = hass.async_create_task(smarthome.async_stop())
            await asyncio.sleep(0)
        proceed.set()
        await starting
        if stop == "unload":
            await stopping

    assert not smarthome.alexa.is_reporting_states
    hass.states.async_set(KITCHEN_LIGHT, "on", {"friendly_name": "Kitchen light"})
    await hass.async_block_till_done()
    assert sent(aioclient_mock, EVENTS_URL) == []


async def test_failed_setup_stops_the_smart_home(
    hass: HomeAssistant,
    home: Home,
    answers: dict[str, Answers],
    config_entry: MockConfigEntry,
    mock_api: AiohttpClientMocker,
) -> None:
    """A setup that fails after the smart home started stops it again."""
    assert await async_setup_component(hass, "homeassistant", {})
    config_entry.add_to_hass(hass)
    started: list[HyperNoesisSmartHome] = []
    start = HyperNoesisSmartHome.async_start

    async def async_start(self: HyperNoesisSmartHome) -> None:
        started.append(self)
        await start(self)

    with (
        patch.object(HyperNoesisSmartHome, "async_start", new=async_start),
        patch(
            "custom_components.hypernoesis.relay.HyperNoesisRelay.async_start",
            side_effect=RuntimeError("relay"),
        ),
    ):
        assert not await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.SETUP_ERROR
    [smarthome] = started
    assert not smarthome.google.should_expose(KITCHEN_LIGHT)
    await smarthome.async_set_links(True, True)
    assert not smarthome.google.is_reporting_state
    assert not smarthome.alexa.is_reporting_states


@pytest.mark.parametrize("entry_options", [{CONF_LLM_HASS_API: ["assist"]}])
async def test_off_without_control_from_voice(
    hass: HomeAssistant, home: Home, setup_integration: MockConfigEntry
) -> None:
    """Without control from /voice there is no way in, and no smart home."""
    assert setup_integration.runtime_data.smarthome is None
