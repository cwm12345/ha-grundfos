"""Test storing a control mode and setpoint as the pump's own."""

# Written by Claude, guided by Chris.

from datetime import timedelta
from unittest.mock import patch

from freezegun.api import FrozenDateTimeFactory
from modbus_connection import ModbusTimeoutError
from modbus_connection.mock import MockModbusConnection
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)
from pytest_homeassistant_custom_component.components.diagnostics import (
    get_diagnostics_for_config_entry,
)
from pytest_homeassistant_custom_component.typing import ClientSessionGenerator

from custom_components.grundfos.const import DOMAIN
from homeassistant.components.number import (
    ATTR_VALUE,
    DOMAIN as NUMBER_DOMAIN,
    SERVICE_SET_VALUE,
)
from homeassistant.components.select import (
    ATTR_OPTION,
    DOMAIN as SELECT_DOMAIN,
    SERVICE_SELECT_OPTION,
)
from homeassistant.const import (
    ATTR_ENTITY_ID,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import issue_registry as ir

from .sim import Magna3

MODE = "select.magna3_stored_control_mode"
SETPOINT = "number.magna3_stored_setpoint"
PENDING = "binary_sensor.magna3_setting_change_pending"
COPY_FLAG = "binary_sensor.magna3_copytolocal_flag"
RESULT = "sensor.magna3_last_store_result"
CLEAR = "sensor.magna3_copytolocal_flag_clear"
PROBLEM = "binary_sensor.magna3_stored_setting_problem"
FLOW = "sensor.magna3_flow"


@pytest.fixture
def magna3(mock_connection: MockModbusConnection) -> Magna3:
    """Make the mock unit behave like the live MAGNA3 (local, constant flow 63.81 %)."""
    return Magna3(mock_connection.for_unit(1))


async def _wait(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, seconds: int
) -> None:
    freezer.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)


async def _poll(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    await _wait(hass, freezer, 31)


async def _power_off(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, magna3: Magna3
) -> None:
    magna3.unit.fail_requests(ModbusTimeoutError())
    await _poll(hass, freezer)


async def _power_on(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, magna3: Magna3
) -> None:
    magna3.power_cycle()
    magna3.unit.fail_requests(None)
    await _poll(hass, freezer)


async def _select(hass: HomeAssistant, option: str) -> None:
    await hass.services.async_call(
        SELECT_DOMAIN,
        SERVICE_SELECT_OPTION,
        {ATTR_ENTITY_ID: MODE, ATTR_OPTION: option},
        blocking=True,
    )


async def _set_setpoint(hass: HomeAssistant, value: float) -> None:
    await hass.services.async_call(
        NUMBER_DOMAIN,
        SERVICE_SET_VALUE,
        {ATTR_ENTITY_ID: SETPOINT, ATTR_VALUE: value},
        blocking=True,
    )


def _state(hass: HomeAssistant, entity_id: str) -> str:
    return hass.states.get(entity_id).state


def _issue(
    issue_registry: ir.IssueRegistry, entry: MockConfigEntry
) -> ir.IssueEntry | None:
    return issue_registry.async_get_issue(DOMAIN, f"stored_setting_{entry.entry_id}")


async def test_controls_show_the_pump_setting(
    hass: HomeAssistant, magna3: Magna3, init_integration: MockConfigEntry
) -> None:
    """The select and number start on the pump's own setting, nothing pending."""
    assert _state(hass, MODE) == "constant_flow"
    assert _state(hass, SETPOINT) == "63.81"
    assert _state(hass, PENDING) == STATE_OFF
    assert _state(hass, COPY_FLAG) == STATE_OFF
    assert _state(hass, RESULT) == STATE_UNKNOWN
    assert _state(hass, CLEAR) == STATE_UNKNOWN
    assert _state(hass, PROBLEM) == STATE_OFF
    assert hass.states.get(MODE).attributes["pending"] is False


async def test_store_while_the_pump_is_on(
    hass: HomeAssistant,
    magna3: Magna3,
    init_integration: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A mode and setpoint changed together go in as one store, seconds later."""
    await _select(hass, "constant_pressure")
    await _set_setpoint(hass, 58.08)
    assert _state(hass, PENDING) == STATE_ON
    assert _state(hass, MODE) == "constant_pressure"
    assert _state(hass, SETPOINT) == "58.08"
    assert hass.states.get(MODE).attributes["pump_control_mode"] == "constant_flow"
    assert magna3.writes == []

    await _wait(hass, freezer, 6)

    assert magna3.local == (3, 5807)
    assert magna3.writes[0] == (101, [4, 0, 5808])
    # The store, then straight away the round trip that clears the latched flag.
    assert magna3.control_writes == [3, 19, 18, 0, 3, 0]
    assert _state(hass, RESULT) == "stored"
    assert "copy bit after each step" in hass.states.get(RESULT).attributes["details"]
    assert _state(hass, CLEAR) == "cleared"
    assert "now [remote 0" in hass.states.get(CLEAR).attributes["details"]
    assert not magna3.copy_bit
    assert _state(hass, PENDING) == STATE_OFF
    assert _state(hass, MODE) == "constant_pressure"

    await _poll(hass, freezer)
    assert _state(hass, COPY_FLAG) == STATE_OFF
    assert _state(hass, SETPOINT) == "58.07"


async def test_the_next_power_up_checks_the_setting_held(
    hass: HomeAssistant,
    magna3: Magna3,
    init_integration: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    issue_registry: ir.IssueRegistry,
) -> None:
    """The power-up after a store reads the setting back and writes nothing."""
    await _select(hass, "constant_pressure")
    await _wait(hass, freezer, 6)
    assert _state(hass, RESULT) == "stored"

    await _power_off(hass, freezer, magna3)
    assert _state(hass, FLOW) == STATE_UNAVAILABLE
    assert _state(hass, MODE) == "constant_pressure"  # still usable
    magna3.writes.clear()
    await _power_on(hass, freezer, magna3)

    assert magna3.writes == []
    assert _state(hass, RESULT) == "stored"
    assert not issue_registry.async_get_issue(
        DOMAIN, f"stored_setting_{init_integration.entry_id}"
    )
    assert init_integration.runtime_data.control.verify_due is False


async def test_a_flag_that_does_not_clear_is_tried_again(
    hass: HomeAssistant,
    magna3: Magna3,
    init_integration: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A flag still latched after the clear is a problem, tried again later."""
    magna3.clear_works = False
    await _select(hass, "constant_pressure")
    await _wait(hass, freezer, 6)
    assert _state(hass, RESULT) == "stored"
    assert _state(hass, CLEAR) == "still_set"
    assert magna3.copy_bit
    issue = _issue(ir.async_get(hass), init_integration)
    assert issue.translation_key == "copy_flag_clear_failed"
    assert issue.severity is ir.IssueSeverity.ERROR
    assert issue.translation_placeholders["outcome"] == "still_set"
    assert _state(hass, PROBLEM) == STATE_ON
    assert hass.states.get(PROBLEM).attributes["key"] == "copy_flag_clear_failed"
    assert "ERROR" in caplog.text
    assert "copy flag clear failed (still_set)" in caplog.text

    magna3.clear_works = True
    magna3.writes.clear()
    await _poll(hass, freezer)
    assert magna3.writes == []  # not on every poll

    await _wait(hass, freezer, 600)
    assert _state(hass, CLEAR) == "cleared"
    assert not magna3.copy_bit
    assert magna3.control_writes == [3, 0]
    assert not _issue(ir.async_get(hass), init_integration)
    assert _state(hass, PROBLEM) == STATE_OFF


async def test_a_clear_cut_off_twice_is_a_problem(
    hass: HomeAssistant,
    magna3: Magna3,
    init_integration: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    issue_registry: ir.IssueRegistry,
) -> None:
    """One cut-off clear is tried again quietly; a second in a row is a problem."""
    device = init_integration.runtime_data.device
    with patch.object(
        device, "async_clear_copy_to_local", side_effect=ModbusTimeoutError()
    ):
        await _select(hass, "constant_pressure")
        await _wait(hass, freezer, 6)
        assert _state(hass, RESULT) == "stored"
        assert _state(hass, CLEAR) == "interrupted"
        assert not _issue(issue_registry, init_integration)

        await _wait(hass, freezer, 600)
        assert _state(hass, CLEAR) == "interrupted"
        assert _issue(issue_registry, init_integration).translation_key == (
            "copy_flag_clear_failed"
        )
        assert _state(hass, PROBLEM) == STATE_ON

    await _wait(hass, freezer, 600)
    assert _state(hass, CLEAR) == "cleared"
    assert not _issue(issue_registry, init_integration)


async def test_choosing_the_same_mode_again_still_clears_the_flag(
    hass: HomeAssistant,
    magna3: Magna3,
    init_integration: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A schedule that re-picks the stored mode doesn't skip a pending clear."""
    magna3.clear_works = False
    await _select(hass, "constant_pressure")
    await _wait(hass, freezer, 6)
    await _power_off(hass, freezer, magna3)
    await _select(hass, "constant_pressure")
    magna3.clear_works = True
    await _power_on(hass, freezer, magna3)

    assert _state(hass, RESULT) == "already_held"
    assert _state(hass, CLEAR) == "cleared"
    assert not magna3.copy_bit


async def test_change_queued_while_the_pump_is_off(
    hass: HomeAssistant,
    magna3: Magna3,
    init_integration: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """With the pump off, a change waits for its next power-up."""
    await _power_off(hass, freezer, magna3)
    await _select(hass, "proportional_pressure")
    await _set_setpoint(hass, 50.24)
    await _wait(hass, freezer, 6)
    assert _state(hass, PENDING) == STATE_ON
    assert magna3.writes == []

    await _power_on(hass, freezer, magna3)

    assert magna3.local == (6, 5023)
    assert _state(hass, RESULT) == "stored"
    assert _state(hass, PENDING) == STATE_OFF


async def test_a_mode_takes_its_remembered_setpoint(
    hass: HomeAssistant,
    magna3: Magna3,
    init_integration: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Flipping the mode back brings back the setpoint that mode had."""
    await _select(hass, "constant_pressure")
    await _set_setpoint(hass, 58.08)
    await _wait(hass, freezer, 6)
    assert magna3.local == (3, 5807)

    await _select(hass, "constant_flow")
    assert _state(hass, SETPOINT) == "63.81"
    await _wait(hass, freezer, 6)
    assert magna3.local == (7, 6380)


async def test_a_setting_already_held_writes_nothing(
    hass: HomeAssistant,
    magna3: Magna3,
    init_integration: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Choosing the pump's own setting clears the queue without a write."""
    await _select(hass, "constant_flow")
    await _wait(hass, freezer, 6)
    assert _state(hass, RESULT) == "already_held"
    assert _state(hass, PENDING) == STATE_OFF
    assert magna3.writes == []


async def test_never_takes_over_a_pump_in_remote(
    hass: HomeAssistant,
    magna3: Magna3,
    init_integration: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    issue_registry: ir.IssueRegistry,
) -> None:
    """A pump driven by something else is left alone, with a repair issue."""
    unit = magna3.unit
    unit.holding[101], unit.holding[103] = 6, 5024
    magna3.remote = True
    magna3._publish()

    await _select(hass, "constant_pressure")
    await _wait(hass, freezer, 6)

    assert magna3.writes == []
    assert _state(hass, RESULT) == "pump_in_remote"
    assert _state(hass, PENDING) == STATE_ON
    issue = _issue(issue_registry, init_integration)
    assert issue is not None
    assert issue.translation_key == "store_failed"
    assert issue.translation_placeholders["outcome"] == "pump_in_remote"
    assert _state(hass, PROBLEM) == STATE_ON

    await _poll(hass, freezer)
    await _wait(hass, freezer, 600)  # tried again: read, still in remote
    assert magna3.writes == []
    assert _state(hass, RESULT) == "pump_in_remote"

    magna3.remote = False  # the other master hands back, the pump stays on
    magna3._publish()
    await _wait(hass, freezer, 600)
    assert _state(hass, RESULT) == "stored"
    assert _state(hass, PENDING) == STATE_OFF
    assert not _issue(issue_registry, init_integration)
    assert _state(hass, PROBLEM) == STATE_OFF


async def test_a_failed_check_hands_back_and_raises_an_issue(
    hass: HomeAssistant,
    magna3: Magna3,
    init_integration: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    issue_registry: ir.IssueRegistry,
) -> None:
    """A copy bit that won't set leaves the pump local, the change queued."""
    magna3.copy_sets = False
    await _select(hass, "constant_pressure")
    await _wait(hass, freezer, 6)
    assert _state(hass, RESULT) == "copy_not_set"
    assert magna3.control_writes == [3, 19, 0]
    assert not magna3.remote
    assert _state(hass, PENDING) == STATE_ON
    assert issue_registry.async_get_issue(
        DOMAIN, f"stored_setting_{init_integration.entry_id}"
    )

    magna3.copy_sets = True
    await _wait(hass, freezer, 600)  # still on: tried again 10 minutes later
    assert _state(hass, RESULT) == "stored"
    assert _state(hass, PENDING) == STATE_OFF


async def test_power_lost_part_way(
    hass: HomeAssistant,
    magna3: Magna3,
    init_integration: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    issue_registry: ir.IssueRegistry,
) -> None:
    """A store cut off part way is tried again at the next power-up."""
    magna3.unit.fail_write(100, ModbusTimeoutError())
    await _select(hass, "constant_pressure")
    await _wait(hass, freezer, 6)
    assert _state(hass, RESULT) == "interrupted"
    assert _state(hass, PENDING) == STATE_ON
    assert not issue_registry.async_get_issue(
        DOMAIN, f"stored_setting_{init_integration.entry_id}"
    )

    magna3.unit.fail_write(100, None)
    await _power_off(hass, freezer, magna3)
    await _power_on(hass, freezer, magna3)
    assert _state(hass, RESULT) == "stored"


async def test_a_store_cut_off_twice_is_a_problem(
    hass: HomeAssistant,
    magna3: Magna3,
    init_integration: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    issue_registry: ir.IssueRegistry,
) -> None:
    """A second cut-off in a row isn't the pump losing power: it's a problem."""
    magna3.unit.fail_write(100, ModbusTimeoutError())
    await _select(hass, "constant_pressure")
    await _wait(hass, freezer, 6)
    assert not _issue(issue_registry, init_integration)

    await _wait(hass, freezer, 600)
    assert _state(hass, RESULT) == "interrupted"
    issue = _issue(issue_registry, init_integration)
    assert issue.translation_key == "store_failed"
    assert issue.translation_placeholders["outcome"] == "interrupted"

    magna3.unit.fail_write(100, None)
    await _wait(hass, freezer, 600)
    assert _state(hass, RESULT) == "stored"
    assert not _issue(issue_registry, init_integration)


async def test_a_setting_that_does_not_hold(
    hass: HomeAssistant,
    magna3: Magna3,
    init_integration: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    issue_registry: ir.IssueRegistry,
) -> None:
    """A stored setting gone by the next power-up is reported, not re-stored."""
    await _select(hass, "constant_pressure")
    await _wait(hass, freezer, 6)
    await _power_off(hass, freezer, magna3)
    magna3.local = (7, 6381)  # changed at the pump
    magna3.writes.clear()
    await _power_on(hass, freezer, magna3)

    assert _state(hass, RESULT) == "not_held"
    assert magna3.writes == []
    issue = issue_registry.async_get_issue(
        DOMAIN, f"stored_setting_{init_integration.entry_id}"
    )
    assert issue.translation_key == "setting_not_held"
    assert _state(hass, MODE) == "constant_flow"


async def test_a_queued_change_survives_a_restart(
    hass: HomeAssistant,
    magna3: Magna3,
    init_integration: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """The queue is kept across a reload, and applied when the pump answers."""
    await _power_off(hass, freezer, magna3)
    await _select(hass, "constant_pressure")

    await hass.config_entries.async_unload(init_integration.entry_id)
    await hass.async_block_till_done()
    magna3.power_cycle()
    magna3.unit.fail_requests(None)
    await hass.config_entries.async_setup(init_integration.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert magna3.local == (3, 6380)
    assert _state(hass, RESULT) == "stored"


async def test_an_open_problem_survives_a_restart(
    hass: HomeAssistant,
    magna3: Magna3,
    init_integration: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    issue_registry: ir.IssueRegistry,
) -> None:
    """Repair issues don't outlast a restart, so an open one is raised again."""
    magna3.copy_sets = False
    await _select(hass, "constant_pressure")
    await _wait(hass, freezer, 6)
    await _power_off(hass, freezer, magna3)

    await hass.config_entries.async_unload(init_integration.entry_id)
    await hass.async_block_till_done()
    ir.async_delete_issue(hass, DOMAIN, f"stored_setting_{init_integration.entry_id}")
    magna3.unit.fail_requests(None)
    await hass.config_entries.async_setup(init_integration.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    issue = _issue(issue_registry, init_integration)
    assert issue.translation_key == "store_failed"
    assert issue.translation_placeholders["outcome"] == "copy_not_set"
    assert _state(hass, PROBLEM) == STATE_ON


async def test_no_mode_known(
    hass: HomeAssistant,
    magna3: Magna3,
    mock_config_entry: MockConfigEntry,
    patch_unit: None,
) -> None:
    """A pump in a mode the select doesn't offer needs a mode chosen first."""
    magna3.local = (128, 5000)  # AUTOADAPT
    magna3._publish()
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()

    assert _state(hass, MODE) == STATE_UNKNOWN
    with pytest.raises(ServiceValidationError):
        await _set_setpoint(hass, 50)
    await _select(hass, "constant_flow")
    assert _state(hass, SETPOINT) == "50.0"


async def test_diagnostics_show_the_queue(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    magna3: Magna3,
    init_integration: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Diagnostics carry the queued change and what was learned."""
    await _power_off(hass, freezer, magna3)
    await _select(hass, "constant_pressure")
    result = await get_diagnostics_for_config_entry(hass, hass_client, init_integration)
    stored = result["stored_setting"]
    assert stored["pending"] == {"control_mode": 4, "setpoint": 6381}
    assert stored["local"] == {"control_mode": 7, "setpoint": 6381}
    assert stored["setpoints"] == {"constant_flow": 6381, "constant_pressure": 6381}


async def test_removing_the_entry_forgets_the_queue(
    hass: HomeAssistant,
    hass_storage: dict,
    magna3: Magna3,
    init_integration: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Removing the pump removes its stored queue and its repair issue."""
    magna3.copy_sets = False
    await _select(hass, "constant_pressure")
    await _wait(hass, freezer, 6)
    assert _issue(ir.async_get(hass), init_integration)
    key = f"{DOMAIN}.{init_integration.entry_id}"
    assert key in hass_storage

    await hass.config_entries.async_remove(init_integration.entry_id)
    await hass.async_block_till_done()
    assert key not in hass_storage
    assert not _issue(ir.async_get(hass), init_integration)
