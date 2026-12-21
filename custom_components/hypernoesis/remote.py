"""Control from /voice: what a voice call from outside the house may reach.

A voice call on HyperNoesis reaches this home through the relay, with the tools
of the LLM API in this module. It offers only devices exposed to Assist whose
kind is safe to control from outside the house: never locks, alarms, garage
doors, gates or doors, and nothing whose kind this module does not know. Every
target of a call is resolved before anything runs, and a call that would reach
any other device is refused as a whole.
"""

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from decimal import Decimal
from enum import Enum
from operator import attrgetter
from typing import Any, Final, override

import voluptuous as vol

from homeassistant.components import conversation
from homeassistant.components.homeassistant.exposed_entities import async_should_expose
from homeassistant.core import HomeAssistant, State, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import (
    area_registry as ar,
    config_validation as cv,
    device_registry as dr,
    entity_registry as er,
    intent,
    llm,
)
from homeassistant.util import dt as dt_util, yaml as yaml_util
from homeassistant.util.hass_dict import HassKey

from .const import DOMAIN, REMOTE_API_ID

try:
    import probatio as schema
except ImportError:  # Home Assistant 2026.8 still uses voluptuous
    schema = vol  # type: ignore[assignment]
    INVALID: tuple[type[Exception], ...] = (vol.Invalid,)
else:
    INVALID = (schema.Invalid, vol.Invalid)

# Exposure to Assist decides what a voice call may see, as for the voice
# assistants in the house.
ASSISTANT: Final = conversation.DOMAIN

# The kinds of device a voice call from outside the house may reach. Any other
# kind, also one that Home Assistant adds later, is left out: locks, alarms,
# valves, sirens, buttons, scenes, scripts, automations, helpers and groups
# among them.
SAFE_DOMAINS: Final = frozenset(
    {
        "binary_sensor",
        "climate",
        "fan",
        "humidifier",
        "lawn_mower",
        "light",
        "media_player",
        "sensor",
        "switch",
        "todo",
        "vacuum",
        "water_heater",
        "weather",
    }
)
COVER_DOMAIN: Final = "cover"
# Covers only of these kinds: never doors, garage doors, gates or windows, and
# never a cover that does not say what it is.
SAFE_COVER_CLASSES: Final = frozenset(
    {"awning", "blind", "curtain", "damper", "shade", "shutter"}
)

# The intents a voice call may use, with the domains whose devices each can
# change. None: any domain, so every target is checked against the rules above.
REMOTE_INTENTS: Final[dict[str, frozenset[str] | None]] = {
    intent.INTENT_TURN_ON: None,
    intent.INTENT_TURN_OFF: None,
    intent.INTENT_SET_POSITION: frozenset({COVER_DOMAIN, "valve"}),
    intent.INTENT_STOP_MOVING: frozenset({COVER_DOMAIN, "valve"}),
    "HassLightSet": frozenset({"light"}),
    "HassClimateSetTemperature": frozenset({"climate"}),
    "HassFanSetSpeed": frozenset({"fan"}),
    "HassHumidifierSetpoint": frozenset({"humidifier"}),
    "HassHumidifierMode": frozenset({"humidifier"}),
    "HassMediaPause": frozenset({"media_player"}),
    "HassMediaUnpause": frozenset({"media_player"}),
    "HassMediaNext": frozenset({"media_player"}),
    "HassMediaPrevious": frozenset({"media_player"}),
    "HassMediaPlayerMute": frozenset({"media_player"}),
    "HassMediaPlayerUnmute": frozenset({"media_player"}),
    "HassSetVolume": frozenset({"media_player"}),
    "HassSetVolumeRelative": frozenset({"media_player"}),
    "HassVacuumStart": frozenset({"vacuum"}),
    "HassVacuumReturnToBase": frozenset({"vacuum"}),
    "HassLawnMowerStartMowing": frozenset({"lawn_mower"}),
    "HassLawnMowerDock": frozenset({"lawn_mower"}),
    "HassListAddItem": frozenset({"todo"}),
    "HassListCompleteItem": frozenset({"todo"}),
}

# Error codes of a refused call, as the relay passes them to the voice call.
CODE_NOT_ALLOWED: Final = "target.not_allowed"
CODE_NOT_FOUND: Final = "target.not_found"
CODE_INVALID_ARGUMENTS: Final = "tool.invalid_arguments"

AREA_SEPARATOR: Final = " – "
DEFAULT_HOME_NAMES: Final = {"el": "Σπίτι", "en": "Home"}

NOT_ALLOWED_MESSAGE: Final = (
    "This would also reach a device that cannot be controlled from outside the "
    "house. Name the devices, or narrow the request by domain or device class."
)
NO_DEVICES_PROMPT: Final = (
    "No device of this home can be controlled from outside the house. Only if "
    "the user wants to control a device, tell them to expose it to Assist in "
    "Home Assistant."
)
PROMPT: Final = (
    "You control the devices of this home through Home Assistant, from outside "
    "the house. Only the devices listed below can be reached. Locks, alarms, "
    "garage doors, gates and doors can never be controlled from outside the "
    "house: if the user asks for one, say that it works only at home.\n"
    "When controlling a device, prefer passing just its name and domain. When "
    "controlling an area, prefer passing just the area and the domain.\n"
    "For the current state of a device, call `GetLiveContext`."
)
HOMES_PROMPT: Final = (
    'The areas are written as "<home> – <room>", as the devices are in more '
    "than one home. Pass the whole label as the area."
)
LIVE_ATTRIBUTES: Final = frozenset(
    {
        "brightness",
        "current_position",
        "current_temperature",
        "device_class",
        "humidity",
        "media_album_name",
        "media_artist",
        "media_title",
        "percentage",
        "temperature",
        "temperature_unit",
        "unit_of_measurement",
        "volume_level",
    }
)

DATA_REMOTE: HassKey[RemoteRegistration] = HassKey(f"{DOMAIN}_remote")


class RemoteToolError(HomeAssistantError):
    """A call from outside the house that is refused before anything runs."""

    def __init__(self, code: str, message: str) -> None:
        """Initialize the error with the code the relay passes on."""
        super().__init__(message)
        self.code = code


@callback
def async_is_allowed(
    state: State, entity_entry: er.RegistryEntry | None = None
) -> bool:
    """Return if a device may be reached from outside the house."""
    if state.domain != COVER_DOMAIN:
        return state.domain in SAFE_DOMAINS
    classes = {
        device_class
        for device_class in (
            entity_entry.device_class if entity_entry else None,
            entity_entry.original_device_class if entity_entry else None,
            state.attributes.get("device_class"),
        )
        if device_class
    }
    return bool(classes) and classes <= SAFE_COVER_CLASSES


@callback
def async_get_allowed_states(
    hass: HomeAssistant,
) -> list[tuple[State, er.RegistryEntry | None]]:
    """Return the devices exposed to Assist that may be reached from outside."""
    entities = er.async_get(hass)
    allowed: list[tuple[State, er.RegistryEntry | None]] = []
    for state in sorted(hass.states.async_all(), key=attrgetter("name")):
        if not async_should_expose(hass, ASSISTANT, state.entity_id):
            continue
        entity_entry = entities.async_get(state.entity_id)
        if async_is_allowed(state, entity_entry):
            allowed.append((state, entity_entry))
    return allowed


def default_home_name(language: str) -> str:
    """Return the name of a home before the person names it."""
    return DEFAULT_HOME_NAMES.get(
        language.split("-", maxsplit=1)[0].lower(), DEFAULT_HOME_NAMES["en"]
    )


class RemoteControlAPI(llm.API):
    """The tools a voice call from outside the house may use."""

    def __init__(
        self, hass: HomeAssistant, homes: Callable[[], Mapping[str, str]]
    ) -> None:
        """Initialize the API; homes maps area ids to the name of their home."""
        super().__init__(
            hass=hass, id=REMOTE_API_ID, name="HyperNoesis: control from /voice"
        )
        self._homes = homes

    @override
    async def async_get_api_instance(
        self, llm_context: llm.LLMContext
    ) -> llm.APIInstance:
        """Return the tools and the list of devices that may be reached."""
        allowed = async_get_allowed_states(self.hass)
        domains = {state.domain for state, _ in allowed}
        tools: list[llm.Tool] = []
        if allowed:
            tools.append(GetLiveContextTool(self))
            tools.extend(
                GuardedIntentTool(llm.IntentTool(handler.intent_type, handler), self)
                for handler in sorted(
                    intent.async_get(self.hass), key=attrgetter("intent_type")
                )
                if handler.intent_type in REMOTE_INTENTS
                # Only the handlers of Home Assistant itself, which the check
                # of the targets was written for: never one that replaced them.
                and type(handler).__module__.startswith("homeassistant.")
                and (
                    (reach := REMOTE_INTENTS[handler.intent_type]) is None
                    or reach & domains
                )
            )
        tools.append(GetDateTimeTool())
        return llm.APIInstance(
            api=self,
            api_prompt=self.async_prompt(allowed),
            llm_context=llm_context,
            tools=tools,
            custom_serializer=llm.selector_serializer,
        )

    @callback
    def async_prompt(self, allowed: list[tuple[State, er.RegistryEntry | None]]) -> str:
        """Return the prompt: the devices that may be reached and their areas."""
        if not allowed:
            return NO_DEVICES_PROMPT
        labels = self.async_area_labels(allowed)
        prompt = [PROMPT]
        if any(AREA_SEPARATOR in label for label in labels.values()):
            prompt.append(HOMES_PROMPT)
        prompt.extend(
            [
                "An overview of the areas and the devices that can be reached:",
                yaml_util.dump(
                    [
                        _describe(self.hass, state, entity_entry, labels)
                        for state, entity_entry in allowed
                    ]
                ),
            ]
        )
        return "\n".join(prompt)

    @callback
    def async_area_labels(
        self, allowed: list[tuple[State, er.RegistryEntry | None]]
    ) -> dict[str, str]:
        """Return the label of each area that holds a device that may be reached.

        An area is labelled "<home> – <room>" only when its devices are in more
        than one home; otherwise it keeps its own name.
        """
        areas = ar.async_get(self.hass)
        homes = self._homes()
        default = default_home_name(self.hass.config.language)
        area_ids = {
            area_id
            for _, entity_entry in allowed
            if (area_id := _area_id(self.hass, entity_entry)) is not None
        }
        names = {
            area.id: (area.name, homes.get(area.id) or default)
            for area_id in area_ids
            if (area := areas.async_get_area(area_id)) is not None
        }
        if len({home for _, home in names.values()}) < 2:
            return {area_id: room for area_id, (room, _) in names.items()}
        return {
            area_id: f"{home}{AREA_SEPARATOR}{room}"
            for area_id, (room, home) in names.items()
        }

    @callback
    def async_with_area_ids(self, args: Mapping[str, Any]) -> dict[str, Any]:
        """Replace an area written as "<home> – <room>" with the id of the room."""
        args = dict(args)
        area = args.get("area")
        if not isinstance(area, str) or AREA_SEPARATOR not in area:
            return args
        wanted = area.strip().casefold()
        labels = self.async_area_labels(async_get_allowed_states(self.hass))
        for area_id, label in labels.items():
            if label.casefold() == wanted:
                args["area"] = area_id
                break
        return args


class GuardedIntentTool(llm.Tool):
    """An intent that runs only when all its targets may be reached."""

    integration = DOMAIN

    def __init__(self, tool: llm.IntentTool, api: RemoteControlAPI) -> None:
        """Wrap the intent tool of Home Assistant."""
        self.name = tool.name
        self.description = tool.description
        self.parameters = tool.parameters
        if title := getattr(tool, "title", None):
            self.title = title
        if (annotations := getattr(tool, "annotations", None)) is not None:
            self.annotations = annotations
        self._tool = tool
        self._api = api
        self._reach = REMOTE_INTENTS[tool.name]

    @override
    async def async_call(
        self,
        hass: HomeAssistant,
        tool_input: llm.ToolInput,
        llm_context: llm.LLMContext,
    ) -> Any:
        """Check every target, then run the intent."""
        args = self._api.async_with_area_ids(
            {
                key: value
                for key, value in tool_input.tool_args.items()
                # Some models send blank values for the slots they leave out.
                if _text(value) is not None or not isinstance(value, str | None)
            }
        )
        try:
            checked = self.parameters(args)
        except INVALID as err:
            raise RemoteToolError(CODE_INVALID_ARGUMENTS, str(err)) from err
        async_check_targets(hass, checked, self._reach)
        return await self._tool.async_call(
            hass,
            replace(tool_input, tool_args=args),
            # The intent looks for its targets among the devices exposed to
            # Assist, as the check did.
            replace(llm_context, assistant=ASSISTANT),
        )


@callback
def async_check_targets(
    hass: HomeAssistant, args: Mapping[str, Any], reach: frozenset[str] | None
) -> None:
    """Refuse a call that could reach a device outside the rules.

    The targets are matched as the intent matches them, with fewer constraints,
    so they include every device the intent could change.
    """
    name = _text(args.get("name"))
    if name is not None and name.casefold() == "all":
        # The intents leave out the name when it is "all".
        name = None
    constraints = intent.MatchTargetsConstraints(
        name=name,
        area_name=_text(args.get("area")),
        floor_name=_text(args.get("floor")),
        domains=_texts(args.get("domain")) or (set(reach) if reach else None),
        device_classes=_texts(args.get("device_class")) or None,
        assistant=ASSISTANT,
        allow_duplicate_names=True,
    )
    if not constraints.has_constraints:
        raise RemoteToolError(
            CODE_NOT_FOUND, "Name a device, an area or a kind of device."
        )
    result = intent.async_match_targets(hass, constraints)
    if not result.is_match:
        raise RemoteToolError(CODE_NOT_FOUND, _no_match_message(result))
    entities = er.async_get(hass)
    if not all(
        async_is_allowed(state, entities.async_get(state.entity_id))
        for state in result.states
    ):
        raise RemoteToolError(CODE_NOT_ALLOWED, NOT_ALLOWED_MESSAGE)


class GetLiveContextTool(llm.Tool):
    """The current state of the devices that may be reached."""

    name = "GetLiveContext"
    description = (
        "Provides real-time information about the CURRENT state, value, or mode "
        "of the devices that can be reached from outside the house. Use it to "
        "answer questions about current conditions, and as the first step of "
        "conditional actions. You may filter by name, domain and area."
    )
    parameters = schema.Schema(
        {
            schema.Optional(
                "name", description="Filter by device name or alias."
            ): cv.string,
            schema.Optional(
                "domain",
                description="Filter by domain, e.g. 'light'. One or a list.",
            ): schema.Any(cv.string, [cv.string]),
            schema.Optional("area", description="Filter by area."): cv.string,
        }
    )
    integration = DOMAIN

    def __init__(self, api: RemoteControlAPI) -> None:
        """Initialize the tool."""
        self._api = api

    @override
    async def async_call(
        self,
        hass: HomeAssistant,
        tool_input: llm.ToolInput,
        llm_context: llm.LLMContext,
    ) -> Any:
        """Return the states, filtered by name, domain and area."""
        try:
            args = self.parameters(self._api.async_with_area_ids(tool_input.tool_args))
        except INVALID as err:
            raise RemoteToolError(CODE_INVALID_ARGUMENTS, str(err)) from err
        allowed = async_get_allowed_states(hass)
        if not allowed:
            return _tool_result({"success": False, "error": NO_DEVICES_PROMPT})

        domains = _texts(args.get("domain"))
        constraints = intent.MatchTargetsConstraints(
            name=_text(args.get("name")),
            area_name=_text(args.get("area")),
            domains={domain.lower() for domain in domains} or None,
            allow_duplicate_names=True,
        )
        if constraints.has_constraints:
            result = intent.async_match_targets(
                hass, constraints, states=[state for state, _ in allowed]
            )
            if not result.is_match:
                return _tool_result(
                    {"success": False, "error": _no_match_message(result)}
                )
            matched = {state.entity_id for state in result.states}
            allowed = [item for item in allowed if item[0].entity_id in matched]

        labels = self._api.async_area_labels(async_get_allowed_states(hass))
        return _tool_result(
            {
                "success": True,
                "result": "\n".join(
                    [
                        "Live Context: the devices that can be reached and their state:",
                        yaml_util.dump(
                            [
                                _describe(hass, state, entity_entry, labels, live=True)
                                for state, entity_entry in allowed
                            ]
                        ),
                    ]
                ),
            }
        )


class GetDateTimeTool(llm.Tool):
    """The current date and time of the home."""

    name = "GetDateTime"
    description = "Provides the current date and time of the home."
    integration = DOMAIN

    @override
    async def async_call(
        self,
        hass: HomeAssistant,
        tool_input: llm.ToolInput,
        llm_context: llm.LLMContext,
    ) -> Any:
        """Return the date and time in the time zone of the home."""
        now = dt_util.now()
        return _tool_result(
            {
                "success": True,
                "result": {
                    "date": now.strftime("%Y-%m-%d"),
                    "time": now.strftime("%H:%M:%S"),
                    "timezone": now.strftime("%Z"),
                    "weekday": now.strftime("%A"),
                },
            }
        )


@dataclass
class RemoteRegistration:
    """The API, registered once for every entry that turned it on."""

    api: RemoteControlAPI
    unregister: Callable[[], None]
    homes: dict[str, Mapping[str, str]] = field(default_factory=dict)


@callback
def async_enable_remote_api(
    hass: HomeAssistant, entry_id: str, homes: Mapping[str, str]
) -> RemoteControlAPI:
    """Register the API, or add an entry and its home names to it."""
    if (registration := hass.data.get(DATA_REMOTE)) is None:
        entries: dict[str, Mapping[str, str]] = {}

        def merged_homes() -> dict[str, str]:
            merged: dict[str, str] = {}
            for entry_homes in entries.values():
                for area_id, home in entry_homes.items():
                    merged.setdefault(area_id, home)
            return merged

        api = RemoteControlAPI(hass, merged_homes)
        registration = RemoteRegistration(
            api, llm.async_register_api(hass, api), entries
        )
        hass.data[DATA_REMOTE] = registration
    registration.homes[entry_id] = homes
    return registration.api


@callback
def async_disable_remote_api(hass: HomeAssistant, entry_id: str) -> None:
    """Remove an entry; the API goes with the last one."""
    if (registration := hass.data.get(DATA_REMOTE)) is None:
        return
    registration.homes.pop(entry_id, None)
    if not registration.homes:
        registration.unregister()
        del hass.data[DATA_REMOTE]


def _area_id(hass: HomeAssistant, entity_entry: er.RegistryEntry | None) -> str | None:
    """Return the area of an entity, or of its device."""
    if entity_entry is None:
        return None
    if entity_entry.area_id:
        return entity_entry.area_id
    if not entity_entry.device_id or not (
        device := dr.async_get(hass).async_get(entity_entry.device_id)
    ):
        return None
    # Home Assistant 2026.12 lets a device take the area of another one.
    if (
        effective_area_id := getattr(dr, "async_get_effective_area_id", None)
    ) is not None:
        return effective_area_id(hass, device)
    return device.area_id


def _describe(
    hass: HomeAssistant,
    state: State,
    entity_entry: er.RegistryEntry | None,
    labels: Mapping[str, str],
    *,
    live: bool = False,
) -> dict[str, Any]:
    """Describe a device for the prompt or, with its state, for the live context."""
    info: dict[str, Any] = {
        "names": ", ".join(
            intent.async_get_entity_aliases(hass, entity_entry, state=state)
        ),
        "domain": state.domain,
    }
    if (area_id := _area_id(hass, entity_entry)) and area_id in labels:
        info["areas"] = labels[area_id]
    if live:
        info["state"] = state.state
        if attributes := {
            str(name): str(value) if isinstance(value, (Enum, Decimal, int)) else value
            for name, value in state.attributes.items()
            if name in LIVE_ATTRIBUTES
        }:
            info["attributes"] = attributes
    return info


def _tool_result(data: dict[str, Any]) -> Any:
    """Return the data as a tool result of this version of Home Assistant."""
    if (tool_result := getattr(llm, "ToolResult", None)) is not None:
        return tool_result(data=data)
    return data


def _text(value: Any) -> str | None:
    """Return a slot value as text, or None when it is missing or blank."""
    if isinstance(value, str) and value.strip():
        return value
    return None


def _texts(value: Any) -> set[str]:
    """Return a slot value of one text or a list as a set of texts."""
    values: Iterable[Any] = [value] if isinstance(value, str) else value or ()
    return {text for item in values if (text := _text(item)) is not None}


def _no_match_message(result: intent.MatchTargetsResult) -> str:
    """Say why no device matched."""
    reason = result.no_match_reason
    if reason is intent.MatchFailedReason.INVALID_AREA:
        return f"There is no area {result.no_match_name}."
    if reason is intent.MatchFailedReason.INVALID_FLOOR:
        return f"There is no floor {result.no_match_name}."
    return "No device that can be reached matches."
