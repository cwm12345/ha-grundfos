"""The Grundfos integration."""

# Written by Claude, guided by Chris.

from __future__ import annotations

from modbus_connection import ModbusTcpParams

from homeassistant.components.modbus import async_get_unit
from homeassistant.const import CONF_HOST, CONF_PORT, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.storage import Store

from .const import CONF_UNIT_ID, DOMAIN
from .control import STORAGE_VERSION, issue_id
from .coordinator import GrundfosConfigEntry, GrundfosCoordinator
from .grundfos_modbus import GrundfosPump

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
]


def unique_id_for(host: str, port: int, unit_id: int) -> str:
    """Return the config entry unique ID for one pump."""
    return f"{host}:{port}:{unit_id}"


async def async_setup_entry(hass: HomeAssistant, entry: GrundfosConfigEntry) -> bool:
    """Set up a Grundfos pump from a config entry."""
    unit = async_get_unit(
        hass,
        entry,
        ModbusTcpParams(host=entry.data[CONF_HOST], port=entry.data[CONF_PORT]),
        entry.data[CONF_UNIT_ID],
    )
    coordinator = GrundfosCoordinator(hass, entry, GrundfosPump(unit))
    await coordinator.control.async_load()
    await coordinator.async_config_entry_first_refresh()

    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: GrundfosConfigEntry) -> bool:
    """Unload a config entry."""
    entry.runtime_data.control.async_shutdown()
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: GrundfosConfigEntry) -> None:
    """Forget a removed pump's queued change and learned setpoints."""
    await Store[dict](
        hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}"
    ).async_remove()
    ir.async_delete_issue(hass, DOMAIN, issue_id(entry.entry_id))
