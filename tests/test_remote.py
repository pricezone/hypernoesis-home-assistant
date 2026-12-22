"""Tests of what a voice call from outside the house may reach."""

from typing import Any

import pytest

from custom_components.hypernoesis.const import DOMAIN, REMOTE_API_ID
from custom_components.hypernoesis.remote import (
    CODE_INVALID_ARGUMENTS,
    CODE_NOT_ALLOWED,
    CODE_NOT_FOUND,
    RemoteControlAPI,
    RemoteToolError,
    async_disable_remote_api,
    async_enable_remote_api,
    default_home_name,
)
from homeassistant.components.homeassistant.exposed_entities import (
    async_expose_entity,
    async_should_expose,
)
from homeassistant.core import Context, HomeAssistant
from homeassistant.helpers import entity_registry as er, intent, llm

from .remote_home import (
    BEDROOM_LIGHT,
    EXCLUDED,
    GARAGE_HEATER,
    KITCHEN_LIGHT,
    LIVING_BLINDS,
    OUTSIDE_TEMPERATURE,
    Home,
    add_entity,
    async_setup_home,
)


@pytest.fixture
async def home(hass: HomeAssistant) -> Home:
    """Set up the test home."""
    return await async_setup_home(hass)


def _api(hass: HomeAssistant, homes: dict[str, str] | None = None) -> RemoteControlAPI:
    return RemoteControlAPI(hass, lambda: homes or {})


def _context() -> llm.LLMContext:
    return llm.LLMContext(
        platform=DOMAIN,
        context=Context(),
        language="en",
        assistant="conversation",
        device_id=None,
    )


async def _call(api: RemoteControlAPI, name: str, args: dict[str, Any]) -> Any:
    instance = await api.async_get_api_instance(_context())
    result = await instance.async_call_tool(
        llm.ToolInput(tool_name=name, tool_args=args)
    )
    return getattr(result, "data", result)


async def test_prompt_lists_only_allowed_devices(
    hass: HomeAssistant, home: Home
) -> None:
    """The prompt and the tools reach only safe devices exposed to Assist."""
    instance = await _api(hass).async_get_api_instance(_context())

    for name in (
        "Kitchen light",
        "Garage heater",
        "Living room blinds",
        "Outside temperature",
    ):
        assert name in instance.api_prompt
    for name in (
        "Front lock",
        "Entrance",
        "Home alarm",
        "Garage door",
        "Garden gate",
        "Back door",
        "Patio cover",
        "Open gate",
        "Bedroom light",
    ):
        assert name not in instance.api_prompt
    assert "areas: Kitchen" in instance.api_prompt
    assert " – " not in instance.api_prompt

    names = {tool.name for tool in instance.tools}
    assert {
        "GetDateTime",
        "GetLiveContext",
        "HassSetPosition",
        "HassStopMoving",
        "HassTurnOff",
        "HassTurnOn",
    } <= names
    # Scripts, timers and the intents of integrations not loaded are left out.
    assert not names & {"HassStartTimer", "HassCancelAllTimers", "HassLightSet"}
    assert all(tool.name not in {"script", "open_gate"} for tool in instance.tools)


async def test_nothing_exposed(hass: HomeAssistant, home: Home) -> None:
    """Without safe devices exposed, only the date and time are offered."""
    for entity_id in (KITCHEN_LIGHT, GARAGE_HEATER, LIVING_BLINDS, OUTSIDE_TEMPERATURE):
        async_expose_entity(hass, "conversation", entity_id, False)

    instance = await _api(hass).async_get_api_instance(_context())

    assert [tool.name for tool in instance.tools] == ["GetDateTime"]
    assert "No device of this home can be controlled" in instance.api_prompt


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        # By name, alias and entity id.
        ("HassTurnOff", {"name": "Front lock"}),
        ("HassTurnOff", {"name": "front lock", "domain": ["lock"]}),
        ("HassTurnOff", {"name": "Entrance"}),
        ("HassTurnOff", {"name": "lock.front_lock"}),
        ("HassTurnOff", {"name": "Home alarm"}),
        ("HassTurnOn", {"name": "Garage door"}),
        ("HassTurnOn", {"name": "Garden gate"}),
        ("HassTurnOn", {"name": "Back door"}),
        ("HassTurnOn", {"name": "Patio cover"}),
        ("HassTurnOn", {"name": "Open gate"}),
        ("HassSetPosition", {"name": "Garage door", "position": 100}),
        ("HassStopMoving", {"name": "Garden gate"}),
        # By area: the garage holds the heater and the garage door.
        ("HassTurnOn", {"area": "Garage"}),
        ("HassTurnOff", {"area": "garage"}),
        ("HassTurnOff", {"area": "Kitchen"}),
        ("HassSetPosition", {"area": "Garage", "position": 0}),
        ("HassTurnOff", {"name": "all", "area": "Hall"}),
        # By floor: the ground floor holds the lock.
        ("HassTurnOff", {"floor": "Ground floor"}),
        ("HassTurnOff", {"floor": "Ground floor", "domain": ["lock"]}),
        # By domain and device class.
        ("HassTurnOff", {"domain": ["lock"]}),
        ("HassTurnOff", {"domain": ["alarm_control_panel"]}),
        ("HassTurnOn", {"domain": ["cover"]}),
        ("HassTurnOn", {"domain": "cover"}),
        ("HassTurnOn", {"domain": ["script"]}),
        ("HassTurnOn", {"device_class": ["garage"]}),
        ("HassTurnOn", {"domain": ["cover"], "device_class": ["gate"]}),
        ("HassSetPosition", {"position": 50}),
        ("HassStopMoving", {}),
    ],
)
async def test_refuses_a_target_outside_the_rules(
    hass: HomeAssistant, home: Home, tool: str, args: dict[str, Any]
) -> None:
    """A call that could reach a lock, an alarm or a door runs nothing at all."""
    with pytest.raises(RemoteToolError) as err:
        await _call(_api(hass), tool, args)

    assert err.value.code == CODE_NOT_ALLOWED
    assert home.calls() == []


async def test_refuses_a_target_by_its_home_and_room(
    hass: HomeAssistant, home: Home
) -> None:
    """An area written with its home is checked like the room itself."""
    api = _api(hass, {home.garage.id: "Summer house"})

    with pytest.raises(RemoteToolError) as err:
        await _call(api, "HassTurnOff", {"area": "Summer house – Garage"})

    assert err.value.code == CODE_NOT_ALLOWED
    assert home.calls() == []


@pytest.mark.parametrize(
    ("tool", "args", "expected"),
    [
        (
            "HassTurnOn",
            {"name": "Kitchen light"},
            [
                ("homeassistant", "turn_on", KITCHEN_LIGHT),
                ("light", "turn_on", [KITCHEN_LIGHT]),
            ],
        ),
        (
            "HassTurnOff",
            {"area": "Garage", "domain": ["switch"]},
            [
                ("homeassistant", "turn_off", GARAGE_HEATER),
                ("switch", "turn_off", [GARAGE_HEATER]),
            ],
        ),
        (
            "HassTurnOff",
            {"domain": ["cover"], "device_class": ["blind"]},
            [("cover", "close_cover", LIVING_BLINDS)],
        ),
        (
            "HassSetPosition",
            {"area": "Living room", "position": 30},
            [("cover", "set_cover_position", LIVING_BLINDS)],
        ),
    ],
)
async def test_runs_a_call_within_the_rules(
    hass: HomeAssistant,
    home: Home,
    tool: str,
    args: dict[str, Any],
    expected: list[tuple[str, str, Any]],
) -> None:
    """A call whose targets are all allowed runs as Home Assistant runs it."""
    result = await _call(_api(hass), tool, args)
    await hass.async_block_till_done()

    assert result["response_type"] == "action_done"
    assert home.calls() == expected


async def test_room_written_with_its_home(hass: HomeAssistant, home: Home) -> None:
    """With rooms in two homes, a room is reached by "<home> – <room>"."""
    api = _api(hass, {home.living_room.id: "Εξοχικό"})

    instance = await api.async_get_api_instance(_context())
    assert "areas: Εξοχικό – Living room" in instance.api_prompt
    assert "areas: Home – Kitchen" in instance.api_prompt
    assert '"<home> – <room>"' in instance.api_prompt

    await _call(
        api, "HassTurnOn", {"area": "Εξοχικό – Living room", "domain": ["cover"]}
    )
    await hass.async_block_till_done()
    assert home.calls() == [("cover", "open_cover", LIVING_BLINDS)]


async def test_one_home_name_keeps_the_rooms(hass: HomeAssistant, home: Home) -> None:
    """When every room is in the same home, the rooms keep their own names."""
    homes = {area.id: "Σπίτι" for area in (home.kitchen, home.garage, home.garden)}
    hass.config.language = "el"

    instance = await _api(hass, homes).async_get_api_instance(_context())

    assert " – " not in instance.api_prompt
    assert "areas: Kitchen" in instance.api_prompt


async def test_unknown_target(hass: HomeAssistant, home: Home) -> None:
    """A name that matches no device that may be reached runs nothing."""
    for args in ({"name": "Pool pump"}, {"name": "Bedroom light"}, {"area": "Attic"}):
        with pytest.raises(RemoteToolError) as err:
            await _call(_api(hass), "HassTurnOn", args)
        assert err.value.code == CODE_NOT_FOUND
    with pytest.raises(RemoteToolError) as err:
        await _call(_api(hass), "HassTurnOn", {})
    assert err.value.code == CODE_NOT_FOUND
    assert home.calls() == []


async def test_invalid_arguments(hass: HomeAssistant, home: Home) -> None:
    """Arguments outside the schema of the intent run nothing."""
    for args in (
        {"name": "Kitchen light", "preferred_area_id": home.hall.id},
        {"name": ["Kitchen light"]},
        {"name": "Living room blinds", "position": 400},
    ):
        tool = "HassSetPosition" if "position" in args else "HassTurnOn"
        with pytest.raises(RemoteToolError) as err:
            await _call(_api(hass), tool, args)
        assert err.value.code == CODE_INVALID_ARGUMENTS
    assert home.calls() == []


async def test_blank_slots_are_left_out(hass: HomeAssistant, home: Home) -> None:
    """Blank values some models send for unused slots are dropped."""
    await _call(_api(hass), "HassTurnOn", {"name": "Kitchen light", "area": " "})
    await hass.async_block_till_done()

    assert ("light", "turn_on", [KITCHEN_LIGHT]) in home.calls()


async def test_live_context(hass: HomeAssistant, home: Home) -> None:
    """The live context holds only the devices that may be reached."""
    result = await _call(_api(hass), "GetLiveContext", {})

    assert result["success"] is True
    text = result["result"]
    for entity_name in ("Kitchen light", "Garage heater", "Outside temperature"):
        assert entity_name in text
    assert "12.5" in text
    for entity_name in ("Front lock", "Garage door", "Home alarm", "Bedroom light"):
        assert entity_name not in text

    garage = await _call(_api(hass), "GetLiveContext", {"area": "Garage"})
    assert "Garage heater" in garage["result"]
    assert "Garage door" not in garage["result"]

    lock = await _call(_api(hass), "GetLiveContext", {"name": "Front lock"})
    assert lock["success"] is False
    hall = await _call(_api(hass), "GetLiveContext", {"area": "Hall"})
    assert hall["success"] is False
    covers = await _call(_api(hass), "GetLiveContext", {"domain": "cover"})
    assert "Living room blinds" in covers["result"]
    assert "Garden gate" not in covers["result"]


async def test_date_and_time(hass: HomeAssistant, home: Home) -> None:
    """The date and time come from the home."""
    result = await _call(_api(hass), "GetDateTime", {})

    assert result["success"] is True
    assert set(result["result"]) == {"date", "time", "timezone", "weekday"}


async def test_device_class_from_the_registry(hass: HomeAssistant, home: Home) -> None:
    """A cover changed to a garage door in the registry is never reached."""
    add_entity(
        hass, "cover.shed_shutter", "Shed shutter", "open", device_class="shutter"
    )
    er.async_get(hass).async_update_entity("cover.shed_shutter", device_class="garage")

    with pytest.raises(RemoteToolError) as err:
        await _call(_api(hass), "HassTurnOff", {"name": "Shed shutter"})
    assert err.value.code == CODE_NOT_ALLOWED
    assert home.calls() == []


async def test_replaced_intent_is_not_offered(hass: HomeAssistant, home: Home) -> None:
    """An intent replaced by another integration is not offered."""

    class OtherTurnOn(intent.IntentHandler):
        intent_type = intent.INTENT_TURN_ON
        description = "Turns on anything"

        async def async_handle(
            self, intent_obj: intent.Intent
        ) -> intent.IntentResponse:
            raise AssertionError("never called")

    intent.async_register(hass, OtherTurnOn())

    instance = await _api(hass).async_get_api_instance(_context())

    names = {tool.name for tool in instance.tools}
    assert intent.INTENT_TURN_ON not in names
    assert intent.INTENT_TURN_OFF in names


async def test_registered_once_for_all_entries(hass: HomeAssistant, home: Home) -> None:
    """The API is registered while one entry or more turned it on."""
    api = async_enable_remote_api(hass, "entry-1", {home.kitchen.id: "A"})
    assert async_enable_remote_api(hass, "entry-2", {home.kitchen.id: "B"}) is api
    assert REMOTE_API_ID in {api.id for api in llm.async_get_apis(hass)}

    instance = await llm.async_get_api(hass, REMOTE_API_ID, _context())
    assert "Kitchen" in instance.api_prompt

    async_disable_remote_api(hass, "entry-1")
    assert REMOTE_API_ID in {api.id for api in llm.async_get_apis(hass)}
    async_disable_remote_api(hass, "entry-2")
    assert REMOTE_API_ID not in {api.id for api in llm.async_get_apis(hass)}
    async_disable_remote_api(hass, "entry-2")


def test_default_home_name() -> None:
    """A home is "Σπίτι" in Greek and "Home" otherwise."""
    assert default_home_name("el") == "Σπίτι"
    assert default_home_name("el-GR") == "Σπίτι"
    assert default_home_name("en-GB") == "Home"
    assert default_home_name("de") == "Home"


@pytest.mark.parametrize("entity_id", EXCLUDED)
async def test_excluded_devices_are_exposed(
    hass: HomeAssistant, home: Home, entity_id: str
) -> None:
    """The excluded devices are exposed to Assist: only the rules keep them out."""
    assert async_should_expose(hass, "conversation", entity_id)
    assert not async_should_expose(hass, "conversation", BEDROOM_LIGHT)
