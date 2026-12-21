"""A home with devices that may and may not be reached from outside the house."""

from dataclasses import dataclass
from typing import Any

from pytest_homeassistant_custom_component.common import async_capture_events

from homeassistant.components.homeassistant.exposed_entities import async_expose_entity
from homeassistant.const import EVENT_CALL_SERVICE
from homeassistant.core import Event, HomeAssistant, ServiceCall
from homeassistant.helpers import (
    area_registry as ar,
    entity_registry as er,
    floor_registry as fr,
)
from homeassistant.setup import async_setup_component

# Allowed: reached from outside the house.
KITCHEN_LIGHT = "light.kitchen_light"
GARAGE_HEATER = "switch.garage_heater"
LIVING_BLINDS = "cover.living_room_blinds"
OUTSIDE_TEMPERATURE = "sensor.outside_temperature"
# Never reached from outside the house.
FRONT_LOCK = "lock.front_lock"
HOME_ALARM = "alarm_control_panel.home_alarm"
GARAGE_DOOR = "cover.garage_door"
GARDEN_GATE = "cover.garden_gate"
BACK_DOOR = "cover.back_door"
PATIO_COVER = "cover.patio_cover"
OPEN_GATE_SCRIPT = "script.open_gate"
# Allowed kind, but not exposed to Assist.
BEDROOM_LIGHT = "light.bedroom_light"

EXCLUDED = (
    FRONT_LOCK,
    HOME_ALARM,
    GARAGE_DOOR,
    GARDEN_GATE,
    BACK_DOOR,
    PATIO_COVER,
    OPEN_GATE_SCRIPT,
)


@dataclass
class Home:
    """The areas of the test home and the service calls made in it."""

    kitchen: ar.AreaEntry
    garage: ar.AreaEntry
    hall: ar.AreaEntry
    living_room: ar.AreaEntry
    garden: ar.AreaEntry
    bedroom: ar.AreaEntry
    service_calls: list[Event[Any]]

    def calls(self) -> list[tuple[str, str, Any]]:
        """Return the service calls as (domain, service, entity ids)."""
        return [
            (
                event.data["domain"],
                event.data["service"],
                event.data["service_data"].get("entity_id"),
            )
            for event in self.service_calls
        ]


def add_entity(
    hass: HomeAssistant,
    entity_id: str,
    name: str,
    state: str = "off",
    *,
    area: ar.AreaEntry | None = None,
    device_class: str | None = None,
    aliases: tuple[str, ...] = (),
    exposed: bool = True,
) -> None:
    """Add an entity with a registry entry, its state and its exposure."""
    domain, object_id = entity_id.split(".")
    registry = er.async_get(hass)
    entry = registry.async_get_or_create(
        domain,
        "test",
        object_id,
        suggested_object_id=object_id,
        original_name=name,
        original_device_class=device_class,
    )
    assert entry.entity_id == entity_id
    registry.async_update_entity(
        entity_id,
        area_id=area.id if area else None,
        aliases=[er.COMPUTED_NAME, *aliases],
    )
    attributes: dict[str, Any] = {"friendly_name": name}
    if device_class:
        attributes["device_class"] = device_class
    hass.states.async_set(entity_id, state, attributes)
    async_expose_entity(hass, "conversation", entity_id, exposed)


async def async_setup_home(hass: HomeAssistant) -> Home:
    """Set up the intents and the devices of the home."""
    assert await async_setup_component(hass, "homeassistant", {})
    assert await async_setup_component(hass, "intent", {})

    floors = fr.async_get(hass)
    ground = floors.async_create("Ground floor")
    upstairs = floors.async_create("Upstairs")
    areas = ar.async_get(hass)
    home = Home(
        kitchen=areas.async_create("Kitchen", floor_id=ground.floor_id),
        garage=areas.async_create("Garage", floor_id=ground.floor_id),
        hall=areas.async_create("Hall", floor_id=ground.floor_id),
        living_room=areas.async_create("Living room", floor_id=ground.floor_id),
        garden=areas.async_create("Garden"),
        bedroom=areas.async_create("Bedroom", floor_id=upstairs.floor_id),
        service_calls=[],
    )

    add_entity(hass, KITCHEN_LIGHT, "Kitchen light", area=home.kitchen)
    add_entity(hass, GARAGE_HEATER, "Garage heater", area=home.garage)
    add_entity(
        hass,
        LIVING_BLINDS,
        "Living room blinds",
        "open",
        area=home.living_room,
        device_class="blind",
    )
    add_entity(
        hass,
        OUTSIDE_TEMPERATURE,
        "Outside temperature",
        "12.5",
        area=home.garden,
        device_class="temperature",
    )
    add_entity(
        hass, FRONT_LOCK, "Front lock", "locked", area=home.hall, aliases=("Entrance",)
    )
    add_entity(hass, HOME_ALARM, "Home alarm", "armed_away", area=home.hall)
    add_entity(
        hass,
        GARAGE_DOOR,
        "Garage door",
        "closed",
        area=home.garage,
        device_class="garage",
    )
    add_entity(
        hass,
        GARDEN_GATE,
        "Garden gate",
        "closed",
        area=home.garden,
        device_class="gate",
    )
    add_entity(
        hass, BACK_DOOR, "Back door", "closed", area=home.kitchen, device_class="door"
    )
    add_entity(hass, PATIO_COVER, "Patio cover", "closed", area=home.garden)
    add_entity(hass, OPEN_GATE_SCRIPT, "Open gate", area=home.garden)
    add_entity(hass, BEDROOM_LIGHT, "Bedroom light", area=home.bedroom, exposed=False)

    # Every service a matched intent could call, so a call would be seen.
    for domain, service in (
        ("light", "turn_on"),
        ("light", "turn_off"),
        ("switch", "turn_on"),
        ("switch", "turn_off"),
        ("cover", "open_cover"),
        ("cover", "close_cover"),
        ("cover", "set_cover_position"),
        ("cover", "stop_cover"),
        ("lock", "lock"),
        ("lock", "unlock"),
        ("alarm_control_panel", "turn_off"),
        ("alarm_control_panel", "turn_on"),
        ("script", "turn_on"),
        ("script", "turn_off"),
    ):
        hass.services.async_register(domain, service, _ignore)
    home.service_calls = async_capture_events(hass, EVENT_CALL_SERVICE)
    return home


async def _ignore(call: ServiceCall) -> None:
    """Take a service call and do nothing."""
