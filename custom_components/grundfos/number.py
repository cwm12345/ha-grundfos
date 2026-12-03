"""Set the setpoint a Grundfos pump stores as its own."""

# Written by Claude, guided by Chris.

from __future__ import annotations

from homeassistant.components.number import (
    NumberEntity,
    NumberEntityDescription,
    NumberMode,
)
from homeassistant.const import PERCENTAGE, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import GrundfosConfigEntry
from .entity import GrundfosControlEntity

PARALLEL_UPDATES = 1

STORED_SETPOINT = NumberEntityDescription(
    key="stored_setpoint",
    translation_key="stored_setpoint",
    entity_category=EntityCategory.CONFIG,
    native_min_value=0,
    native_max_value=100,
    native_step=0.01,
    native_unit_of_measurement=PERCENTAGE,
    mode=NumberMode.BOX,
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: GrundfosConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the stored setpoint number."""
    async_add_entities([GrundfosStoredSetpoint(entry, STORED_SETPOINT)])


class GrundfosStoredSetpoint(GrundfosControlEntity, NumberEntity):
    """The pump's own setpoint, or the one queued to replace it.

    A percentage of the setpoint range in closed-loop modes (head for
    constant and proportional pressure, flow for constant flow), so the same
    head is a different percentage in each mode. A change applies to the
    selected mode and is stored at the pump's next power-up.
    """

    @property
    def native_value(self) -> float | None:
        """The queued setpoint, or else the pump's own."""
        target = self.control.target
        return None if target is None else target.setpoint / 100

    async def async_set_native_value(self, value: float) -> None:
        """Queue the setpoint for the selected mode."""
        await self.control.async_request(setpoint=round(value * 100))
