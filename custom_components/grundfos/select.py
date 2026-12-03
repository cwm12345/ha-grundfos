"""Select the control mode a Grundfos pump stores as its own."""

# Written by Claude, guided by Chris.

from __future__ import annotations

from typing import Any

from homeassistant.components.select import SelectEntity, SelectEntityDescription
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .control import MODE_OPTIONS, option_for
from .coordinator import GrundfosConfigEntry
from .entity import GrundfosControlEntity

PARALLEL_UPDATES = 1

STORED_CONTROL_MODE = SelectEntityDescription(
    key="stored_control_mode",
    translation_key="stored_control_mode",
    entity_category=EntityCategory.CONFIG,
    options=list(MODE_OPTIONS),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: GrundfosConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the stored control mode select."""
    async_add_entities([GrundfosStoredModeSelect(entry, STORED_CONTROL_MODE)])


class GrundfosStoredModeSelect(GrundfosControlEntity, SelectEntity):
    """The pump's own control mode, or the one queued to replace it.

    A change is stored in the pump at its next power-up, or within seconds if
    it is on. It takes the setpoint last seen or chosen for that mode.
    """

    @property
    def current_option(self) -> str | None:
        """The queued mode, or else the pump's own, if it is one of the options."""
        target = self.control.target
        return None if target is None else option_for(target.control_mode)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """The pump's own setting while a change is queued."""
        local = self.control.local
        return {
            "pending": self.control.pending is not None,
            "pump_control_mode": None
            if local is None
            else option_for(local.control_mode),
        }

    async def async_select_option(self, option: str) -> None:
        """Queue the mode."""
        await self.control.async_request(option=option)
