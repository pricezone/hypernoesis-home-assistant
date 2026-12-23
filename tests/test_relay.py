"""Tests of the connection to the relay, against a fake relay on this computer."""

import asyncio
import base64
from collections.abc import AsyncIterator
import json
import time
from typing import Any
from unittest.mock import patch

from aiohttp import ClientSession, WSMsgType, web
from aiohttp.test_utils import TestServer
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)
from yarl import URL

from custom_components.hypernoesis.const import (
    CONF_AREA_HOMES,
    CONF_HOME_CONTROL,
    CONF_RELAY_STOPPED,
    CONF_REMOTE_CONTROL,
    DOMAIN,
    REMOTE_API_ID,
)
from custom_components.hypernoesis.diagnostics import async_get_config_entry_diagnostics
from custom_components.hypernoesis.relay import (
    MAX_MESSAGE_BYTES,
    MAX_SMARTHOME_RESULT_BYTES,
    USER_AGENT,
    RelayState,
    token_expiry,
)
from custom_components.hypernoesis.smarthome import HyperNoesisSmartHome
from homeassistant.components.homeassistant.exposed_entities import async_expose_entity
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_LLM_HASS_API, __version__ as HA_VERSION
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir, llm
from homeassistant.helpers.json import json_dumps

from .conftest import API_URL, NEW_TOKEN, TOKEN_URL, calls
from .remote_home import (
    BEDROOM_LIGHT,
    KITCHEN_LIGHT,
    Home,
    add_entity,
    async_setup_home,
)

WAIT = 5.0
QUIET = 0.3


class Connection:
    """One connection of the home to the fake relay."""

    def __init__(self, ws: web.WebSocketResponse, headers: dict[str, str]) -> None:
        """Initialize the connection."""
        self.ws = ws
        self.headers = headers
        self.messages: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.closed = asyncio.Event()

    async def next(self, message_type: str, wait: float = WAIT) -> dict[str, Any]:
        """Return the next message of a type, skipping the others."""
        async with asyncio.timeout(wait):
            while True:
                message = await self.messages.get()
                if message["type"] == message_type:
                    return message

    async def nothing(self) -> None:
        """Check that the home sends nothing for a while."""
        await asyncio.sleep(QUIET)
        assert self.messages.empty()

    async def request(
        self, request_id: str, name: str, args: dict[str, Any], method: str = "tool"
    ) -> dict[str, Any]:
        """Send a request and return the response."""
        await self.ws.send_json(
            {
                "type": "request",
                "id": request_id,
                "method": method,
                "params": {"name": name, "args": args},
            }
        )
        response = await self.next("response")
        assert response["id"] == request_id
        return response

    async def platform(
        self, request_id: str, method: str, params: Any
    ) -> dict[str, Any]:
        """Send a request of the platform and return the response."""
        await self.ws.send_json(
            {"type": "request", "id": request_id, "method": method, "params": params}
        )
        response = await self.next("response")
        assert response["id"] == request_id
        return response


class FakeRelay:
    """A relay that accepts the home, records what it sends and can close it."""

    def __init__(self) -> None:
        """Initialize the relay."""
        self.app = web.Application()
        self.app.router.add_get("/v1/home", self._handle)
        self.refuse: list[int] = []
        self.welcome = True
        self.attempts: list[dict[str, str]] = []
        self.connections: asyncio.Queue[Connection] = asyncio.Queue()

    async def connection(self, wait: float = WAIT) -> Connection:
        """Return the next connection of the home."""
        async with asyncio.timeout(wait):
            return await self.connections.get()

    async def no_connection(self) -> None:
        """Check that the home does not connect for a while."""
        await asyncio.sleep(QUIET)
        assert self.connections.empty()

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        self.attempts.append(dict(request.headers))
        if self.refuse:
            return web.Response(status=self.refuse.pop(0))
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        connection = Connection(ws, dict(request.headers))
        self.connections.put_nowait(connection)
        async for message in ws:
            if message.type is not WSMsgType.TEXT:
                continue
            data = json.loads(message.data)
            connection.messages.put_nowait(data)
            if data["type"] == "hello" and self.welcome:
                await ws.send_json(
                    {"type": "welcome", "protocol": 1, "user": {"id": "user-1"}}
                )
        connection.closed.set()
        return ws


@pytest.fixture
def entry_options() -> dict[str, Any]:
    """Turn control from /voice on."""
    return {CONF_LLM_HASS_API: ["assist"], CONF_REMOTE_CONTROL: True}


@pytest.fixture
async def relay(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, socket_enabled: None
) -> AsyncIterator[FakeRelay]:
    """Run the fake relay on this computer and point the integration at it."""
    fake = FakeRelay()
    server = TestServer(fake.app, host="127.0.0.1")
    await server.start_server()
    monkeypatch.setenv("HYPERNOESIS_RELAY_URL", f"ws://127.0.0.1:{server.port}/v1/home")
    # The shared session of the tests answers only mocked requests.
    session = ClientSession()
    with (
        patch(
            "custom_components.hypernoesis.relay.async_get_clientsession",
            return_value=session,
        ),
        patch.multiple(
            "custom_components.hypernoesis.relay",
            BACKOFF_FIRST=0.02,
            BACKOFF_MAX=0.2,
            UPDATE_COOLDOWN=0.05,
            TOKEN_RETRY=0.05,
        ),
    ):
        yield fake
        for entry in hass.config_entries.async_entries(DOMAIN):
            if entry.state is ConfigEntryState.LOADED:
                await hass.config_entries.async_unload(entry.entry_id)
    await session.close()
    await server.close()


@pytest.fixture
async def home(hass: HomeAssistant) -> Home:
    """Set up the test home before the integration."""
    return await async_setup_home(hass)


@pytest.fixture
async def connected(
    hass: HomeAssistant,
    home: Home,
    relay: FakeRelay,
    setup_integration: MockConfigEntry,
) -> Connection:
    """Return the connection of the home after its welcome."""
    connection = await relay.connection()
    await connection.next("hello")
    await _wait_for_state(setup_integration, RelayState.CONNECTED)
    return connection


async def _wait_for_state(entry: MockConfigEntry, state: RelayState) -> None:
    for _ in range(int(WAIT / 0.01)):
        relay = entry.runtime_data.relay
        if relay is not None and relay.state == state:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"The connection did not reach {state}")


def _jwt(expires_in: float) -> str:
    claims = json.dumps({"exp": int(time.time() + expires_in)}).encode()
    return f"header.{base64.urlsafe_b64encode(claims).decode().rstrip('=')}.signature"


@pytest.mark.parametrize("entry_options", [{CONF_LLM_HASS_API: ["assist"]}])
async def test_off_by_default(
    hass: HomeAssistant, relay: FakeRelay, setup_integration: MockConfigEntry
) -> None:
    """Without the option, the home never connects and offers no API."""
    await relay.no_connection()
    assert relay.attempts == []
    assert setup_integration.runtime_data.relay is None
    assert REMOTE_API_ID not in {api.id for api in llm.async_get_apis(hass)}


async def test_hello(
    hass: HomeAssistant,
    home: Home,
    relay: FakeRelay,
    setup_integration: MockConfigEntry,
) -> None:
    """The hello carries the tools and the prompt of the allowed devices."""
    connection = await relay.connection()
    hello = await connection.next("hello")

    assert connection.headers["Authorization"] == "Bearer access-1"
    assert connection.headers["User-Agent"] == USER_AGENT
    assert hello["protocol"] == 1
    assert hello["integration"] == "0.3.0"
    assert hello["homeAssistant"] == HA_VERSION
    assert hello["language"] == "en"
    names = {tool["name"] for tool in hello["tools"]}
    assert {"HassTurnOn", "HassTurnOff", "GetLiveContext", "GetDateTime"} <= names
    for tool in hello["tools"]:
        assert set(tool) <= {"name", "description", "parameters"}
        assert isinstance(tool["parameters"], dict)
    assert "Kitchen light" in hello["prompt"]
    for name in ("Front lock", "Garage door", "Garden gate", "Home alarm", "Open gate"):
        assert name not in hello["prompt"]
        assert name not in json.dumps(hello["tools"])
    assert REMOTE_API_ID in {api.id for api in llm.async_get_apis(hass)}


async def test_update_on_exposure_change(
    hass: HomeAssistant, connected: Connection
) -> None:
    """Exposing a device sends an update; a device outside the rules does not."""
    add_entity(hass, "lock.shed_lock", "Shed lock", "locked")
    await connected.nothing()

    async_expose_entity(hass, "conversation", BEDROOM_LIGHT, True)
    update = await connected.next("update")
    assert "Bedroom light" in update["prompt"]
    assert "Shed lock" not in update["prompt"]
    assert {tool["name"] for tool in update["tools"]} >= {"HassTurnOn"}
    assert update["language"] == "en"

    await hass.config.async_update(language="el")
    update = await connected.next("update")
    assert update["language"] == "el"


async def test_token_before_expiry(
    hass: HomeAssistant,
    home: Home,
    relay: FakeRelay,
    entry_options: dict[str, Any],
    mock_api: AiohttpClientMocker,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    """A fresh token reaches the relay before the last one expires."""
    entry = await _setup_with_short_token(hass, entry_options)
    connection = await relay.connection()
    await connection.next("hello")
    assert calls(aioclient_mock, "post", TOKEN_URL) == []

    message = await connection.next("token")

    assert message == {"type": "token", "token": "access-2"}
    assert len(calls(aioclient_mock, "post", TOKEN_URL)) == 1
    assert entry.data["token"]["access_token"] == "access-2"


async def test_refresh_outlives_the_connection(
    hass: HomeAssistant,
    home: Home,
    relay: FakeRelay,
    entry_options: dict[str, Any],
    mock_api: AiohttpClientMocker,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    """A refresh under way when the connection ends still saves its token.

    Cut off, the new refresh token would be lost, and with it the sign-in.
    """
    entry = await _setup_with_short_token(hass, entry_options)
    connection = await relay.connection()
    await connection.next("hello")
    started = asyncio.Event()
    finish = asyncio.Event()

    async def slow_refresh(
        method: str, url: URL, data: Any
    ) -> AiohttpClientMockResponse:
        started.set()
        await finish.wait()
        return AiohttpClientMockResponse(method, url, json=NEW_TOKEN)

    aioclient_mock.clear_requests()
    aioclient_mock.post(TOKEN_URL, side_effect=slow_refresh)
    async with asyncio.timeout(WAIT):
        await started.wait()
    await connection.ws.close(code=1001)
    await asyncio.sleep(QUIET)
    finish.set()

    connection = await relay.connection()
    assert connection.headers["Authorization"] == "Bearer access-2"
    assert entry.data["token"]["access_token"] == "access-2"
    assert len(calls(aioclient_mock, "post", TOKEN_URL)) == 1


async def _setup_with_short_token(
    hass: HomeAssistant, options: dict[str, Any]
) -> MockConfigEntry:
    """Set up an entry whose access token the relay takes for two seconds."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="HyperNoesis",
        unique_id="user-1",
        data={
            "auth_implementation": DOMAIN,
            "token": {
                # The relay reads the expiry of a JWT: two seconds from now.
                "access_token": _jwt(2),
                "refresh_token": "refresh-1",
                "token_type": "Bearer",
                "expires_in": 3600,
                "expires_at": time.time() + 3600,
            },
        },
        options=options,
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    return entry


@pytest.fixture(autouse=True)
def mock_token(aioclient_mock: AiohttpClientMocker) -> None:
    """Answer token refreshes."""
    aioclient_mock.post(TOKEN_URL, json=NEW_TOKEN)


async def test_request_runs_a_tool(
    hass: HomeAssistant, home: Home, connected: Connection
) -> None:
    """A tool call runs and its result goes back."""
    response = await connected.request("r-1", "HassTurnOn", {"name": "Kitchen light"})
    await hass.async_block_till_done()

    assert response["result"]["response_type"] == "action_done"
    assert "error" not in response
    assert ("light", "turn_on", [KITCHEN_LIGHT]) in home.calls()


async def test_request_unknown_tool(
    hass: HomeAssistant, home: Home, connected: Connection
) -> None:
    """A tool the home does not offer is an error."""
    response = await connected.request("r-2", "HassUnlockEverything", {})

    assert response["error"]["code"] == "tool.unknown"
    assert "result" not in response
    assert home.calls() == []


@pytest.mark.parametrize(
    "args",
    [
        {"name": "Front lock"},
        {"name": "Entrance"},
        {"area": "Garage"},
        {"floor": "Ground floor"},
        {"domain": ["lock"]},
        {"domain": ["cover"]},
    ],
)
async def test_request_refused_target(
    hass: HomeAssistant, home: Home, connected: Connection, args: dict[str, Any]
) -> None:
    """A call that would reach a lock or a door is refused and runs nothing."""
    response = await connected.request("r-3", "HassTurnOff", args)
    await hass.async_block_till_done()

    assert response["error"]["code"] == "target.not_allowed"
    assert len(response["error"]["message"]) <= 500
    assert home.calls() == []


async def test_request_errors(
    hass: HomeAssistant, home: Home, connected: Connection
) -> None:
    """Requests that cannot run get an error code each."""
    unknown_method = await connected.request("r-4", "HassTurnOn", {}, method="state")
    assert unknown_method["error"]["code"] == "request.unknown_method"
    # Alexa and Google Home did not change the answer to an unknown method.
    unknown_smarthome = await connected.platform("r-4b", "smarthome.other", {})
    assert unknown_smarthome["error"]["code"] == "request.unknown_method"

    await connected.ws.send_json({"type": "request", "id": "r-5", "method": "tool"})
    assert (await connected.next("response"))["error"]["code"] == "request.invalid"

    not_found = await connected.request("r-6", "HassTurnOn", {"name": "Pool pump"})
    assert not_found["error"]["code"] == "target.not_found"

    async def slow_tool(*args: Any) -> None:
        await asyncio.sleep(1)

    with (
        patch("custom_components.hypernoesis.relay.REQUEST_TIMEOUT", 0.01),
        patch(
            "custom_components.hypernoesis.remote.GetDateTimeTool.async_call",
            new=slow_tool,
        ),
    ):
        slow = await connected.request("r-7", "GetDateTime", {})
    assert slow["error"]["code"] == "tool.timeout"

    # A request without a usable id gets no answer at all.
    await connected.ws.send_json({"type": "request", "id": "x" * 65, "method": "tool"})
    await connected.nothing()
    assert home.calls() == []


async def test_live_context_through_the_relay(
    hass: HomeAssistant, home: Home, connected: Connection
) -> None:
    """The live context reaches the relay as JSON."""
    response = await connected.request("r-8", "GetLiveContext", {})

    assert response["result"]["success"] is True
    assert "Kitchen light" in response["result"]["result"]
    assert "Front lock" not in response["result"]["result"]


@pytest.mark.parametrize("code", [4001, 4403, 4408, 1001, 1011])
async def test_close_reconnects(
    hass: HomeAssistant, connected: Connection, relay: FakeRelay, code: int
) -> None:
    """After most closes the home connects again with the same token."""
    await connected.ws.close(code=code)

    connection = await relay.connection()
    await connection.next("hello")
    assert connection.headers["Authorization"] == "Bearer access-1"


async def test_close_token_refused(
    hass: HomeAssistant,
    connected: Connection,
    relay: FakeRelay,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    """After 4401 the home refreshes its token and connects again at once."""
    await connected.ws.close(code=4401)

    connection = await relay.connection()
    assert connection.headers["Authorization"] == "Bearer access-2"
    assert len(calls(aioclient_mock, "post", TOKEN_URL)) == 1


@pytest.mark.parametrize(
    ("code", "issue"), [(4000, "relay_replaced"), (4404, "relay_disconnected")]
)
async def test_close_stops(
    hass: HomeAssistant,
    connected: Connection,
    relay: FakeRelay,
    setup_integration: MockConfigEntry,
    code: int,
    issue: str,
) -> None:
    """After 4000 or 4404 the home stays away, also after a restart."""
    await connected.ws.close(code=code)
    await _wait_for_state(setup_integration, RelayState.STOPPED)

    await relay.no_connection()
    issue_id = f"{issue}_{setup_integration.entry_id}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None
    assert setup_integration.options[CONF_RELAY_STOPPED] == issue

    assert await hass.config_entries.async_reload(setup_integration.entry_id)
    await hass.async_block_till_done()
    await relay.no_connection()
    assert setup_integration.runtime_data.relay is None
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None

    # Saving the options connects again and removes the issue.
    result = await hass.config_entries.options.async_init(setup_integration.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_REMOTE_CONTROL: True}
    )
    assert result["step_id"] == "homes"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()

    connection = await relay.connection()
    await connection.next("hello")
    await _wait_for_state(setup_integration, RelayState.CONNECTED)
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None
    assert CONF_RELAY_STOPPED not in setup_integration.options


async def test_option_off_disconnects(
    hass: HomeAssistant,
    connected: Connection,
    relay: FakeRelay,
    setup_integration: MockConfigEntry,
) -> None:
    """Turning the option off closes the connection at once."""
    result = await hass.config_entries.options.async_init(setup_integration.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_REMOTE_CONTROL: False}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()

    await asyncio.wait_for(connected.closed.wait(), WAIT)
    await relay.no_connection()
    assert setup_integration.runtime_data.relay is None
    assert REMOTE_API_ID not in {api.id for api in llm.async_get_apis(hass)}


async def test_unload_disconnects(
    hass: HomeAssistant, connected: Connection, setup_integration: MockConfigEntry
) -> None:
    """Unloading the entry closes the connection."""
    assert await hass.config_entries.async_unload(setup_integration.entry_id)

    await asyncio.wait_for(connected.closed.wait(), WAIT)


async def test_backoff(
    hass: HomeAssistant,
    home: Home,
    relay: FakeRelay,
    config_entry: MockConfigEntry,
    mock_api: AiohttpClientMocker,
) -> None:
    """While the relay is down, the waits double up to the limit."""
    relay.refuse = [503] * 5
    with patch("custom_components.hypernoesis.relay.random") as random:
        random.uniform.side_effect = lambda low, high: low
        config_entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        connection = await relay.connection()
        await connection.next("hello")

    assert len(relay.attempts) == 6
    assert [call.args for call in random.uniform.call_args_list] == [
        (0.01, 0.02),
        (0.02, 0.04),
        (0.04, 0.08),
        (0.08, 0.16),
        (0.1, 0.2),
    ]
    await _wait_for_state(config_entry, RelayState.CONNECTED)
    assert config_entry.runtime_data.relay.attempts == 5


async def test_upgrade_refused(
    hass: HomeAssistant,
    home: Home,
    relay: FakeRelay,
    config_entry: MockConfigEntry,
    mock_api: AiohttpClientMocker,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    """A refused token is replaced once at once; refused again, the home waits."""
    relay.refuse = [401, 401]
    with patch("custom_components.hypernoesis.relay.random") as random:
        random.uniform.side_effect = lambda low, high: low
        config_entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        connection = await relay.connection()

    assert [attempt["Authorization"] for attempt in relay.attempts] == [
        "Bearer access-1",
        "Bearer access-2",
        "Bearer access-2",
    ]
    assert random.uniform.call_count == 1
    assert connection.headers["Authorization"] == "Bearer access-2"


async def test_no_welcome(
    hass: HomeAssistant,
    home: Home,
    relay: FakeRelay,
    config_entry: MockConfigEntry,
    mock_api: AiohttpClientMocker,
) -> None:
    """A relay that never welcomes the home is left and tried again."""
    relay.welcome = False
    with patch("custom_components.hypernoesis.relay.WELCOME_TIMEOUT", 0.05):
        config_entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        first = await relay.connection()
        await asyncio.wait_for(first.closed.wait(), WAIT)
        await relay.connection()
    assert config_entry.runtime_data.relay.last_error == "no_welcome"


async def test_invalid_relay_url(
    hass: HomeAssistant,
    home: Home,
    relay: FakeRelay,
    config_entry: MockConfigEntry,
    mock_api: AiohttpClientMocker,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A relay address that is not wss, except on this computer, is refused."""
    monkeypatch.setenv("HYPERNOESIS_RELAY_URL", "ws://relay.example.com/v1/home")
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert "must use wss" in caplog.text
    assert config_entry.runtime_data.relay is None
    await relay.no_connection()


@pytest.mark.parametrize(
    "entry_options",
    [
        {
            CONF_LLM_HASS_API: ["assist"],
            CONF_REMOTE_CONTROL: True,
            CONF_AREA_HOMES: {"living_room": "Εξοχικό"},
        }
    ],
)
async def test_home_names_in_the_prompt(
    hass: HomeAssistant,
    home: Home,
    relay: FakeRelay,
    setup_integration: MockConfigEntry,
) -> None:
    """The home names of the options label the rooms of the prompt."""
    assert home.living_room.id == "living_room"

    hello = await (await relay.connection()).next("hello")

    assert "Εξοχικό – Living room" in hello["prompt"]
    assert "Home – Kitchen" in hello["prompt"]


async def test_diagnostics(
    hass: HomeAssistant, connected: Connection, setup_integration: MockConfigEntry
) -> None:
    """Diagnostics show the state of the connection and no token."""
    diagnostics = await async_get_config_entry_diagnostics(hass, setup_integration)

    remote = diagnostics["remote_control"]
    assert remote["enabled"] is True
    assert remote["stopped_by_relay"] is None
    assert remote["relay"]["state"] == "connected"
    assert remote["relay"]["relay_host"] == "127.0.0.1"
    assert remote["relay"]["tools"] >= 4
    assert "access-1" not in json.dumps(diagnostics, default=str)


def test_token_expiry() -> None:
    """The expiry is read from a JWT, as the relay reads it."""
    token = _jwt(60)
    assert abs(token_expiry(token) - (time.time() + 60)) < 2
    assert token_expiry("access-1") is None
    assert token_expiry("a.!!!.c") is None
    assert token_expiry("a." + base64.urlsafe_b64encode(b"[1]").decode() + ".c") is None


INSTANCE_ID = "instance-1"


def as_home_control(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Make the entry the one of a Home Control server."""
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_HOME_CONTROL: INSTANCE_ID}
    )


async def test_platform_areas(
    hass: HomeAssistant,
    home: Home,
    connected: Connection,
    setup_integration: MockConfigEntry,
) -> None:
    """The instance page lists the rooms and names the home of one."""
    as_home_control(hass, setup_integration)
    listed = await connected.platform("p-1", "areas.get", {"instanceId": INSTANCE_ID})
    areas = {area["name"]: area for area in listed["result"]["areas"]}
    assert listed["result"]["defaultHome"] == "Home"
    assert areas["Kitchen"] == {
        "areaId": home.kitchen.id,
        "name": "Kitchen",
        "home": "Home",
    }

    named = await connected.platform(
        "p-2",
        "areas.set",
        {"instanceId": INSTANCE_ID, "areaId": home.kitchen.id, "home": " Cottage "},
    )
    areas = {area["name"]: area for area in named["result"]["areas"]}
    assert areas["Kitchen"]["home"] == "Cottage"
    assert setup_integration.options[CONF_AREA_HOMES] == {home.kitchen.id: "Cottage"}
    # The voice agent's list of devices names the homes now.
    update = await connected.next("update")
    assert "Cottage" in update["prompt"]

    await connected.platform(
        "p-3",
        "areas.set",
        {"instanceId": INSTANCE_ID, "areaId": home.kitchen.id, "home": ""},
    )
    assert setup_integration.options[CONF_AREA_HOMES] == {}


async def test_platform_refusals(
    hass: HomeAssistant,
    home: Home,
    connected: Connection,
    setup_integration: MockConfigEntry,
) -> None:
    """Bad platform requests get errors, and nothing changes."""
    as_home_control(hass, setup_integration)
    unknown_room = await connected.platform(
        "p-1",
        "areas.set",
        {"instanceId": INSTANCE_ID, "areaId": "nowhere", "home": "Cottage"},
    )
    assert unknown_room["error"]["code"] == "not_found"
    too_long = await connected.platform(
        "p-2",
        "areas.set",
        {"instanceId": INSTANCE_ID, "areaId": home.kitchen.id, "home": "x" * 51},
    )
    assert too_long["error"]["code"] == "tool.invalid_arguments"
    not_a_dict = await connected.platform("p-3", "areas.get", ["x"])
    assert not_a_dict["error"]["code"] == "request.invalid"
    no_backups = await connected.platform(
        "p-4", "backup.restore", {"instanceId": INSTANCE_ID, "backupId": "b"}
    )
    assert no_backups["error"]["code"] == "backup.unavailable"
    with patch("custom_components.hypernoesis.home_rpc.AGENT_WAIT_SECONDS", 0):
        no_agent = await connected.platform(
            "p-5", "backup.config", {"instanceId": INSTANCE_ID, "enabled": True}
        )
    assert no_agent["error"]["code"] == "backup.unavailable"
    assert setup_integration.options.get(CONF_AREA_HOMES, {}) == {}


async def test_platform_requests_need_this_home_control(
    hass: HomeAssistant,
    home: Home,
    connected: Connection,
    setup_integration: MockConfigEntry,
) -> None:
    """A Home Assistant of one's own, or another server, refuses them all."""
    for method, params in (
        ("areas.get", {}),
        ("areas.set", {"areaId": home.kitchen.id, "home": "Cottage"}),
        ("backup.config", {"enabled": True}),
        ("backup.restore", {"backupId": "b"}),
    ):
        own = await connected.platform(
            "p-1", method, {**params, "instanceId": INSTANCE_ID}
        )
        assert own["error"]["code"] == "home.other"
    as_home_control(hass, setup_integration)
    other = await connected.platform("p-2", "areas.get", {"instanceId": "instance-2"})
    assert other["error"]["code"] == "home.other"
    unnamed = await connected.platform("p-3", "areas.get", {})
    assert unnamed["error"]["code"] == "home.other"
    assert setup_integration.options.get(CONF_AREA_HOMES, {}) == {}


async def test_smarthome_through_the_relay(
    hass: HomeAssistant,
    home: Home,
    connected: Connection,
    setup_integration: MockConfigEntry,
) -> None:
    """Alexa, Google Home and the links reach the home, also without Home Control."""
    discovery = {
        "directive": {
            "header": {
                "namespace": "Alexa.Discovery",
                "name": "Discover",
                "messageId": "message-1",
                "payloadVersion": "3",
            },
            "payload": {"scope": {"type": "BearerToken", "token": "amazon-token"}},
        }
    }
    alexa = await connected.platform("s-1", "smarthome.alexa", {"message": discovery})
    endpoints = alexa["result"]["response"]["event"]["payload"]["endpoints"]
    assert "light#kitchen_light" in {endpoint["endpointId"] for endpoint in endpoints}
    assert "lock#front_lock" not in json.dumps(alexa)

    google = await connected.platform(
        "s-2",
        "smarthome.google",
        {
            "message": {
                "requestId": "request-1",
                "inputs": [{"intent": "action.devices.SYNC"}],
            },
            "agentUserId": "person-1",
        },
    )
    payload = google["result"]["response"]["payload"]
    assert payload["agentUserId"] == "person-1"
    assert KITCHEN_LIGHT in {device["id"] for device in payload["devices"]}

    links = await connected.platform(
        "s-3", "smarthome.links", {"alexa": True, "google": False}
    )
    assert links == {"type": "response", "id": "s-3", "result": {"ok": True}}
    smarthome = setup_integration.runtime_data.smarthome
    assert smarthome is not None
    assert smarthome.alexa.linked
    assert not smarthome.google.linked

    for request_id, method, params in (
        ("s-4", "smarthome.links", {"alexa": True}),
        ("s-5", "smarthome.alexa", ["x"]),
        ("s-6", "smarthome.google", {"message": {}}),
        ("s-7", "smarthome.alexa", {"message": {"directive": {}}}),
    ):
        refused = await connected.platform(request_id, method, params)
        assert refused["error"]["code"] == "smarthome.error"
        assert "result" not in refused


async def test_smarthome_answer_size(
    hass: HomeAssistant, home: Home, connected: Connection
) -> None:
    """A discovery or SYNC of a large home fits; a larger answer is refused."""
    empty = len(json_dumps({"response": ""}).encode())
    for request_id, size in (
        ("s-8", MAX_SMARTHOME_RESULT_BYTES),
        ("s-9", MAX_SMARTHOME_RESULT_BYTES + 1),
    ):
        answer = {"response": "x" * (size - empty)}
        assert len(json_dumps(answer).encode()) == size
        with patch.object(HyperNoesisSmartHome, "async_handle", return_value=answer):
            response = await connected.platform(
                request_id, "smarthome.alexa", {"message": {}}
            )
        if size <= MAX_SMARTHOME_RESULT_BYTES:
            assert response["result"] == answer
            # The whole message stays within the relay's limit.
            assert len(json.dumps(response).encode()) < MAX_MESSAGE_BYTES
        else:
            assert response["error"]["code"] == "smarthome.error"
            assert "result" not in response


async def test_smarthome_links_read_again_after_a_reconnect(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    connected: Connection,
    relay: FakeRelay,
) -> None:
    """The relay cannot pass on the links of a new hello, so /me is read again."""
    me = f"{API_URL}/me"
    assert len(calls(aioclient_mock, "GET", me)) == 1

    await connected.ws.close(code=1011)
    connection = await relay.connection()
    await connection.next("hello")
    for _ in range(int(WAIT / 0.01)):
        if len(calls(aioclient_mock, "GET", me)) == 2:
            break
        await asyncio.sleep(0.01)
    assert len(calls(aioclient_mock, "GET", me)) == 2
