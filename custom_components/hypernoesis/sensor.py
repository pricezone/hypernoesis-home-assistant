"""Diagnostic sensors with the credits of the account."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, override

from homeassistant.components.sensor import (
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .api import Account
from .coordinator import HyperNoesisCoordinator
from .entity import device_info

if TYPE_CHECKING:
    from . import HyperNoesisConfigEntry

PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class HyperNoesisSensorEntityDescription(SensorEntityDescription):
    """Describes a credits sensor."""

    value_fn: Callable[[Account], float]


SENSORS = (
    HyperNoesisSensorEntityDescription(
        key="credits",
        translation_key="credits",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda account: account.credits,
    ),
    HyperNoesisSensorEntityDescription(
        key="used_today",
        translation_key="used_today",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda account: account.used_today,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HyperNoesisConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the credits sensors."""
    coordinator = entry.runtime_data.coordinator
    async_add_entities(
        HyperNoesisSensor(coordinator, entry, description) for description in SENSORS
    )


class HyperNoesisSensor(CoordinatorEntity[HyperNoesisCoordinator], SensorEntity):
    """Credits of the account, as of the last daily check."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    entity_description: HyperNoesisSensorEntityDescription

    def __init__(
        self,
        coordinator: HyperNoesisCoordinator,
        entry: HyperNoesisConfigEntry,
        description: HyperNoesisSensorEntityDescription,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{entry.entry_id}_{description.key}"
        self._attr_device_info = device_info(entry)

    @property
    @override
    def native_value(self) -> float:
        """Return the value."""
        return self.entity_description.value_fn(self.coordinator.data)
