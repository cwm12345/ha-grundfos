"""Store a control mode and setpoint as the pump's own, at the next power-up."""

# Written by Claude, guided by Chris.

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime
import logging
from typing import Any

from modbus_connection import ModbusError

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .grundfos_modbus import (
    ClearOutcome,
    ControlMode,
    GrundfosPump,
    PumpStatus,
    Setting,
    StoreOutcome,
    StoreTiming,
    local_modes,
)

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1

MODE_OPTIONS: dict[str, ControlMode] = {
    "constant_flow": ControlMode.CONSTANT_FLOW,
    "constant_pressure": ControlMode.CONSTANT_PRESSURE,
    "proportional_pressure": ControlMode.PROPORTIONAL_PRESSURE,
}
"""The control modes the stored-mode select offers, by option."""

INTERRUPTED = "interrupted"
"""A store cut off part way, usually by the pump losing power."""
NOT_HELD = "not_held"
"""The setting stored at the previous power-up had gone by this one."""
RESULTS = [*(str(outcome) for outcome in StoreOutcome), INTERRUPTED, NOT_HELD]
"""Every value the last-store-result sensor can take."""
CLEAR_RESULTS = [*(str(outcome) for outcome in ClearOutcome), INTERRUPTED]
"""Every value the CopyToLocal-flag-clear sensor can take."""

STORE_FAILED = "store_failed"
SETTING_NOT_HELD = "setting_not_held"
CLEAR_FAILED = "copy_flag_clear_failed"
"""The problems, each a repair issue's translation key."""

STORE_TIMING = StoreTiming()
APPLY_DELAY = 5
"""Seconds to wait after a change while the pump is on, so a mode and a
setpoint changed together go in as one store."""
RETRY_INTERVAL = 600
"""Seconds between tries while the pump stays on, after a store or a
CopyToLocal flag clear that didn't succeed. A power-up also brings a try."""

_SETTLED = (ClearOutcome.CLEARED, ClearOutcome.NOT_SET)


def issue_id(entry_id: str) -> str:
    """Return the ID of the repair issue for a pump's stored setting."""
    return f"stored_setting_{entry_id}"


def option_for(mode: int | None) -> str | None:
    """Return the select option a control mode read from the pump belongs to."""
    for option, control_mode in MODE_OPTIONS.items():
        if mode in local_modes(control_mode):
            return option
    return None


def _setting(raw: Any) -> Setting | None:
    if not raw:
        return None
    return Setting(ControlMode(raw["control_mode"]), raw["setpoint"])


def _raw(setting: Setting | None) -> dict[str, int] | None:
    if setting is None:
        return None
    return {"control_mode": int(setting.control_mode), "setpoint": setting.setpoint}


class GrundfosControl:
    """The pump's stored (local) control mode and setpoint, and changes to them.

    The CIM module is powered by the pump, and many pumps are only powered
    while something calls for them. A change is stored a few seconds after
    it is made if the pump answers, or else at its next power-up: the first
    poll that answers after one that didn't. A store that fails leaves the
    change queued; it is tried again at each power-up, and every
    ``RETRY_INTERVAL`` while the pump stays on.

    Straight after a store it clears the CopyToLocal flag the store can leave
    latched (retried the same way if that fails). At the next power-up, for
    a pump that loses power, it checks that the setting survived.

    Neither should fail, so any failure is a problem: logged as an error,
    raised as a repair issue and shown by the problem sensor, until a later
    try works. A single cut-off is the exception, since the pump can lose
    power part way: only a second one in a row is a problem.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        device: GrundfosPump,
        notify: Callable[[], None],
    ) -> None:
        """Initialize, empty until ``async_load``."""
        self.hass = hass
        self.entry = entry
        self.device = device
        self._notify = notify
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}"
        )
        self.pending: Setting | None = None
        """The change waiting for the pump, if any."""
        self.last_stored: Setting | None = None
        self.verify_due = False
        """Check the last store held, at the next power-up."""
        self.local: Setting | None = None
        """The pump's own setting as last read, when the select names its mode."""
        self.setpoints: dict[str, int] = {}
        """The setpoint last seen or chosen for each mode."""
        self.last_result: str | None = None
        self.last_result_at: datetime | None = None
        self.last_details: str | None = None
        self.copy_clear: str | None = None
        self.copy_clear_at: datetime | None = None
        self.copy_clear_details: str | None = None
        self.problem: dict[str, str] | None = None
        """The open problem: its issue ``key``, ``outcome`` and ``details``."""
        self._attempted: Setting | None = None
        self._powered = False
        self._stored_this_power_up = False
        self._rerun = False
        self._task: asyncio.Task[None] | None = None
        self._unsub_apply: CALLBACK_TYPE | None = None
        self._unsub_retry: CALLBACK_TYPE | None = None

    @property
    def target(self) -> Setting | None:
        """The pending change, or else the pump's own setting."""
        return self.pending or self.local

    @property
    def issue_id(self) -> str:
        """Return the ID of the repair issue for this pump."""
        return issue_id(self.entry.entry_id)

    async def async_load(self) -> None:
        """Restore what was queued or learned before a restart."""
        data = await self._store.async_load() or {}
        self.pending = _setting(data.get("pending"))
        self.last_stored = _setting(data.get("last_stored"))
        self.verify_due = bool(data.get("verify_due"))
        self.local = _setting(data.get("local"))
        self.setpoints = dict(data.get("setpoints", {}))
        self.last_result = data.get("last_result")
        self.last_result_at = _time(data.get("last_result_at"))
        self.last_details = data.get("last_details")
        self.copy_clear = data.get("copy_clear")
        self.copy_clear_at = _time(data.get("copy_clear_at"))
        self.copy_clear_details = data.get("copy_clear_details")
        # Repair issues don't outlast a restart; raise an open one again.
        if problem := data.get("problem"):
            self._raise_problem(problem["key"], problem["outcome"], problem["details"])

    def as_dict(self) -> dict[str, Any]:
        """Everything that is kept, as stored and as diagnostics show it."""
        return {
            "pending": _raw(self.pending),
            "last_stored": _raw(self.last_stored),
            "verify_due": self.verify_due,
            "local": _raw(self.local),
            "setpoints": self.setpoints,
            "last_result": self.last_result,
            "last_result_at": _iso(self.last_result_at),
            "last_details": self.last_details,
            "copy_clear": self.copy_clear,
            "copy_clear_at": _iso(self.copy_clear_at),
            "copy_clear_details": self.copy_clear_details,
            "problem": self.problem,
        }

    async def _async_save(self) -> None:
        await self._store.async_save(self.as_dict())

    @callback
    def async_shutdown(self) -> None:
        """Stop scheduled tries. A running store is cancelled with the entry."""
        self._cancel_apply()
        self._cancel_retry()

    def _cancel_apply(self) -> None:
        if self._unsub_apply is not None:
            self._unsub_apply()
            self._unsub_apply = None

    def _cancel_retry(self) -> None:
        if self._unsub_retry is not None:
            self._unsub_retry()
            self._unsub_retry = None

    # -- the pump answering or not ------------------------------------------

    @callback
    def async_pump_answered(self, learn: bool) -> None:
        """Handle a poll that answered: learn the setting, start a power-up's work.

        ``learn`` is whether the status and data blocks both answered, so the
        mode and setpoint read are current.
        """
        if learn:
            self._learn()
        if not self._powered:
            self._powered = True
            self._start()

    def _learn(self) -> None:
        status = self.device.status
        user_setpoint = self.device.data.user_setpoint
        option = option_for(status.control_mode_raw)
        if (
            status.flag(PumpStatus.REMOTE) is not False
            or option is None
            or user_setpoint is None
        ):
            return
        local = Setting(MODE_OPTIONS[option], round(user_setpoint * 100))
        if local != self.local:
            self.local = local
            self.setpoints[option] = local.setpoint
            self._store.async_delay_save(self.as_dict, 10)

    @callback
    def async_pump_silent(self) -> None:
        """Handle a poll with no answer: the pump is off; the next answer is a power-up."""
        self._powered = False
        self._attempted = None
        self._stored_this_power_up = False
        self._cancel_retry()  # the power-up brings the next try

    # -- changes ------------------------------------------------------------

    async def async_request(
        self, option: str | None = None, setpoint: int | None = None
    ) -> None:
        """Queue a change of mode, setpoint or both.

        A mode change takes the setpoint last seen or chosen for that mode,
        or else keeps the current one.
        """
        base = self.target
        base_option = option_for(base.control_mode) if base else None
        if option is None:
            option = base_option
            if option is None:
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="no_mode_known"
                )
        if setpoint is None:
            setpoint = self._setpoint_for(option, base, base_option)
        self.setpoints[option] = setpoint
        self.pending = Setting(MODE_OPTIONS[option], setpoint)
        self._attempted = None
        self._cancel_retry()
        await self._async_save()
        self._notify()
        if self._powered:
            self._cancel_apply()
            self._unsub_apply = async_call_later(
                self.hass, APPLY_DELAY, self._apply_now
            )

    def _setpoint_for(
        self, option: str, base: Setting | None, base_option: str | None
    ) -> int:
        """Return the setpoint a change to ``option`` keeps or brings back."""
        if option != base_option and option in self.setpoints:
            return self.setpoints[option]
        if base is not None:
            return base.setpoint
        # The pump runs a mode the select doesn't offer: keep its setpoint.
        user_setpoint = self.device.data.user_setpoint
        if user_setpoint is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="no_setpoint_known"
            )
        return round(user_setpoint * 100)

    @callback
    def _apply_now(self, _: datetime) -> None:
        self._unsub_apply = None
        if self._powered:
            self._start()

    @callback
    def _schedule_retry(self) -> None:
        self._cancel_retry()
        if self._powered:
            self._unsub_retry = async_call_later(
                self.hass, RETRY_INTERVAL, self._retry_now
            )

    @callback
    def _retry_now(self, _: datetime) -> None:
        self._unsub_retry = None
        if self._powered:
            self._attempted = None
            self._start()

    @callback
    def _start(self) -> None:
        # Background tasks start eagerly, so one with nothing to do is already
        # done when it is handed back: check done(), not just None.
        if self._task is not None and not self._task.done():
            self._rerun = True
            return
        self._task = self.entry.async_create_background_task(
            self.hass, self._async_run(), f"{DOMAIN} stored setting"
        )

    async def _async_run(self) -> None:
        while True:
            self._rerun = False
            await self._async_step()
            if not self._rerun or not self._powered:
                break

    async def _async_step(self) -> None:
        pending = self.pending
        if pending is not None and pending != self._attempted:
            outcome = await self._async_store(pending)
            if outcome is not StoreOutcome.ALREADY_HELD:
                return
        # The survival check waits for a later power-up or try, and still runs
        # when a change found the stored setting already held.
        if (
            self.verify_due
            and self.last_stored is not None
            and self.pending is None
            and not self._stored_this_power_up
        ):
            await self._async_verify(self.last_stored)

    async def _async_store(self, setting: Setting) -> StoreOutcome | None:
        """Store ``setting``; return the outcome, or None if cut off."""
        self._attempted = setting
        try:
            result = await self.device.async_store_setting(setting, STORE_TIMING)
        except ModbusError as err:
            details = f"{setting}: {str(err) or type(err).__name__}"
            if self.last_result == INTERRUPTED:
                self._raise_problem(STORE_FAILED, INTERRUPTED, details)
            else:
                _LOGGER.warning(
                    "%s: storing was cut off (%s); trying again later",
                    self.entry.title,
                    details,
                )
            self._record(INTERRUPTED, details)
            self._schedule_retry()
            await self._async_save()
            return None

        outcome = result.outcome
        if outcome.ok and self.pending == setting:
            self.pending = None
        if outcome.wrote:
            self.verify_due = False
        self._record(str(outcome), str(result))
        if outcome.ok:
            _LOGGER.info("%s: %s", self.entry.title, result)
            self._resolve()
        else:
            self._raise_problem(STORE_FAILED, str(outcome), str(result))
            self._schedule_retry()
        if outcome is StoreOutcome.STORED:
            self.last_stored = setting
            self.verify_due = True
            self.local = setting
            self._stored_this_power_up = True
            await self._async_clear_flag(setting)
        await self._async_save()
        return outcome

    async def _async_verify(self, setting: Setting) -> None:
        """Check a stored setting is still held, and clear a latched flag."""
        try:
            state = await self.device.async_read_control_state()
            if state.remote:
                self._schedule_retry()  # can't see the local setting now
                return
            self.verify_due = False
            if not state.holds(setting):
                details = f"{setting}: now [{state}]"
                self._record(NOT_HELD, details)
                self._raise_problem(SETTING_NOT_HELD, NOT_HELD, details)
            elif state.copy_to_local:
                await self._async_clear_flag(setting)
        except ModbusError as err:
            self.verify_due = True
            self._schedule_retry()
            _LOGGER.debug("%s: check cut off: %s", self.entry.title, err)
        finally:
            self._notify()
            await self._async_save()

    async def _async_clear_flag(self, setting: Setting) -> None:
        """Clear a latched CopyToLocal flag; keep trying if it doesn't clear."""
        try:
            clear = await self.device.async_clear_copy_to_local(setting, STORE_TIMING)
        except ModbusError as err:
            outcome = INTERRUPTED
            details = f"{setting}: {str(err) or type(err).__name__}"
            problem = self.copy_clear == INTERRUPTED  # a second cut-off in a row
        else:
            outcome, details, problem = str(clear.outcome), str(clear), True
        self.copy_clear = outcome
        self.copy_clear_at = dt_util.utcnow()
        self.copy_clear_details = details
        self._notify()
        if outcome in _SETTLED:
            _LOGGER.info("%s: CopyToLocal flag %s", self.entry.title, details)
            self._resolve(CLEAR_FAILED)
            return
        if problem:
            self._raise_problem(CLEAR_FAILED, outcome, details)
        else:
            _LOGGER.warning(
                "%s: CopyToLocal flag clear was cut off (%s); trying again later",
                self.entry.title,
                details,
            )
        if outcome != ClearOutcome.SETTING_CHANGED:
            self.verify_due = True  # try the clear again
            self._stored_this_power_up = False
            self._schedule_retry()

    def _record(self, result: str, details: str) -> None:
        self.last_result = result
        self.last_result_at = dt_util.utcnow()
        self.last_details = details
        self._notify()

    def _raise_problem(self, key: str, outcome: str, details: str) -> None:
        """Raise the repair issue; log an error unless it is already open."""
        if self.problem is None or (self.problem["key"], self.problem["outcome"]) != (
            key,
            outcome,
        ):
            _LOGGER.error(
                "%s: %s (%s): %s",
                self.entry.title,
                key.replace("_", " "),
                outcome,
                details,
            )
        self.problem = {"key": key, "outcome": outcome, "details": details}
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            self.issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key=key,
            translation_placeholders={
                "name": self.entry.title,
                "outcome": outcome,
                "details": details,
            },
        )
        self._notify()

    def _resolve(self, *keys: str) -> None:
        """Close the open problem, if it is one of ``keys`` (or any, with none)."""
        if self.problem is None or (keys and self.problem["key"] not in keys):
            return
        _LOGGER.info("%s: %s resolved", self.entry.title, self.problem["key"])
        self.problem = None
        ir.async_delete_issue(self.hass, DOMAIN, self.issue_id)
        self._notify()


def _time(value: str | None) -> datetime | None:
    return dt_util.parse_datetime(value) if value else None


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None
