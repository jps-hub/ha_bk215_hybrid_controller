"""Runtime controller for the BK215 hybrid controller integration."""

import asyncio
from collections.abc import Callable
from datetime import datetime
import logging
import math
import time

from homeassistant.const import STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.helpers.start import async_at_started
from homeassistant.util import dt as dt_util

from .const import (
    APSYSTEMS_HYSTERESIS,
    BOOST_POST_CYCLE_DELAY,
    DEFAULT_DT_CLAMP_THRESHOLD,
    DEFAULT_DT_DEFAULT,
    DEFAULT_INTEGRAL_LIMIT_PCT,
    DEYE_BOOST_HYSTERESIS,
    DEYE_PID_HYSTERESIS,
    MIN_APSYSTEMS_POWER_DUAL,
    MIN_APSYSTEMS_POWER_SINGLE,
    PID_POST_CYCLE_DELAY,
    UPDATE_DEBOUNCE,
    XT500_HYSTERESIS,
)
from .models import ControllerConfig, InverterConfig, RuntimeState

_LOGGER = logging.getLogger(__name__)


class BK215HybridController:
    """Controller that replaces the script-based pipeline."""

    def __init__(
        self,
        hass: HomeAssistant,
        config: ControllerConfig,
        persist_option: Callable[[str, str | bool], None] | None = None,
    ) -> None:
        """Initialize the controller."""
        self.hass = hass
        self.config = config
        self._persist_option = persist_option
        self._tower_full: dict[int, bool] = {}
        self.state = RuntimeState()
        self._unsubs: list[Callable[[], None]] = []
        self._state_listeners: list[Callable[[], None]] = []
        self._lock = asyncio.Lock()
        self._rerun_requested = False
        self._cycle_cancelled = False
        self._stopped = False
        self._started = False
        self._missing_inputs: tuple[str, ...] = ()
        self._unavailable_towers: set[int] = set()
        self._xt500_reset_pending = False
        self._xt500_reset_scheduled = False
        self._xt500_reset_force_zero = False
        self._debounce_unsub: Callable[[], None] | None = None
        self._start_unsub: Callable[[], None] | None = None

    async def async_start(self) -> None:
        """Start listeners and the periodic loop."""
        self._xt500_reset_pending = self.has_xt500
        self._update_full_charge_timestamps()
        self.state.automatic_enabled = self.config.automatic_enabled
        self.state.boost_enabled = False
        self.state.inverter1_manual = self.config.inverter1_manual
        self.state.inverter2_manual = self.config.inverter2_manual
        self.state.inverter3_manual = self.config.inverter3_manual
        self.state.inverter4_manual = self.config.inverter4_manual
        if self.state.automatic_enabled:
            self.state.system_state = "inv_off"
            self.state.inverter1_helper = self._is_on(
                self.config.inverter1.switch_entity
            )
            self.state.inverter2_helper = self.config.inverter2.exists and self._is_on(
                self.config.inverter2.switch_entity
            )
            self.state.inverter3_helper = self.config.inverter3.exists and self._is_on(
                self.config.inverter3.switch_entity
            )
            self.state.inverter4_helper = self.config.inverter4.exists and self._is_on(
                self.config.inverter4.switch_entity
            )
        else:
            self.state.system_state = "inactive"
            self.state.system_state_tower1 = "inactive"
            self.state.system_state_tower2 = "inactive"
            self.state.inverter1_helper = False
            self.state.inverter2_helper = False
            self.state.inverter3_helper = False
            self.state.inverter4_helper = False

        tracked_entities = [
            self.config.power_sensor_entity,
            self.config.avg_battery_soc,
            self.config.inverter1.switch_entity,
        ]
        if self.config.inverter2.exists:
            tracked_entities.append(self.config.inverter2.switch_entity)
        if self.config.tower2_enabled:
            tracked_entities.append(self.config.avg_battery_soc_2)
            if self.config.tower2_storage_type == "xt500":
                tracked_entities.extend(
                    (
                        self.config.xt500_soc_entity,
                        self.config.xt500_discharge_limit_entity,
                        self.config.xt500_pv_input_power_entity,
                        self.config.xt500_system_power_grid_entity,
                        self.config.xt500_grid_power_setpoint_entity,
                        self.config.xt500_max_inverter_power_setpoint_entity,
                    )
                )
        if self.config.ev3600_tower1_enabled:
            tracked_entities.extend(
                (
                    self.config.ev3600_charge_mode_tower1,
                    self.config.ev3600_charge_power_tower1,
                )
            )
        if self.config.tower2_enabled and self.config.ev3600_tower2_enabled:
            tracked_entities.extend(
                (
                    self.config.ev3600_charge_mode_tower2,
                    self.config.ev3600_charge_power_tower2,
                )
            )
        if self.config.inverter3.exists:
            tracked_entities.append(self.config.inverter3.switch_entity)
        if self.config.inverter4.exists:
            tracked_entities.append(self.config.inverter4.switch_entity)

        self._unsubs.append(
            async_track_state_change_event(
                self.hass,
                [entity for entity in tracked_entities if entity],
                self._handle_state_change,
            )
        )
        self._unsubs.append(
            async_track_time_interval(
                self.hass,
                self._handle_interval,
                self.config.interval,
            )
        )
        self._start_unsub = async_at_started(self.hass, self._start_after_bootstrap)

    async def async_stop(self) -> None:
        """Stop listeners."""
        self._stopped = True
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        if self._debounce_unsub:
            self._debounce_unsub()
            self._debounce_unsub = None
        if self._start_unsub:
            self._start_unsub()
            self._start_unsub = None
        async with self._lock:
            if self.has_xt500:
                self._xt500_reset_pending = True
                self._xt500_reset_force_zero |= self.state.xt500_charge_mode_enabled
                await self._async_reset_xt500_charge_setpoint()

    @callback
    def async_add_state_listener(
        self, listener: Callable[[], None]
    ) -> Callable[[], None]:
        """Register a listener for controller state updates."""
        self._state_listeners.append(listener)

        @callback
        def _remove_listener() -> None:
            if listener in self._state_listeners:
                self._state_listeners.remove(listener)

        return _remove_listener

    @callback
    def _notify_state_listeners(self) -> None:
        """Notify entities that controller state changed."""
        for listener in tuple(self._state_listeners):
            listener()

    @property
    def boost_active(self) -> bool:
        """Return whether boost mode is currently active."""
        return self.state.boost_enabled

    @property
    def inverter1_active(self) -> bool:
        """Return whether inverter 1 is currently active."""
        return self.state.inverter1_helper

    @property
    def inverter2_active(self) -> bool:
        """Return whether inverter 2 is currently active."""
        return self.config.inverter2.exists and self.state.inverter2_helper

    @property
    def inverter1_switch_on(self) -> bool:
        """Return the actual on/off state of the inverter 1 switch entity."""
        return self._is_on(self.config.inverter1.switch_entity)

    @property
    def possible_system_power(self) -> float:
        """Return the sum of rated power of all configured, non-manual inverters."""
        return (
            (
                self.config.inverter1.rated_power
                if not self.state.inverter1_manual
                else 0.0
            )
            + (
                self.config.inverter2.rated_power
                if self.config.inverter2.exists and not self.state.inverter2_manual
                else 0.0
            )
            + (
                self.config.inverter3.rated_power
                if self.config.inverter3.exists and not self.state.inverter3_manual
                else 0.0
            )
            + (
                self.config.inverter4.rated_power
                if self.config.inverter4.exists and not self.state.inverter4_manual
                else 0.0
            )
        )

    @property
    def inverter1_last_output(self) -> float:
        """Return the last written output value of inverter 1 control entity."""
        if not self.state.automatic_enabled:
            return 0.0
        return self._get_float(self.config.inverter1.control_entity)

    @property
    def inverter2_last_output(self) -> float:
        """Return the last written output value of inverter 2 control entity."""
        if not self.state.automatic_enabled:
            return 0.0
        return self._get_float(self.config.inverter2.control_entity)

    @property
    def inverter3_last_output(self) -> float:
        """Return the last written output value of inverter 3 control entity."""
        if not self.state.automatic_enabled:
            return 0.0
        return self._get_float(self.config.inverter3.control_entity)

    @property
    def inverter4_last_output(self) -> float:
        """Return the last written output value of inverter 4 control entity."""
        if not self.state.automatic_enabled:
            return 0.0
        return self._get_float(self.config.inverter4.control_entity)

    @property
    def xt500_last_output(self) -> float:
        """Return the XT500 grid power setpoint in watts."""
        if not self.state.automatic_enabled or not self.config.inverter3.is_xt500:
            return 0.0
        return self._get_float(self.config.xt500_grid_power_setpoint_entity)

    @property
    def inverter2_switch_on(self) -> bool:
        """Return the actual on/off state of the inverter 2 switch entity."""
        return self.config.inverter2.exists and self._is_on(
            self.config.inverter2.switch_entity
        )

    @property
    def has_inverter2(self) -> bool:
        """Return whether a second inverter is configured."""
        return self.config.inverter2.exists

    @property
    def has_xt500(self) -> bool:
        """Return whether tower 2 uses an XT500."""
        return self.config.tower2_enabled and self.config.inverter3.is_xt500

    @property
    def xt500_charge_mode_enabled(self) -> bool:
        """Return whether XT500 grid charging is enabled."""
        return self.state.xt500_charge_mode_enabled

    @property
    def xt500_charge_power_value(self) -> float:
        """Return the XT500 grid charge power in watts."""
        return self.config.xt500_charge_power

    @callback
    def async_set_xt500_charge_mode_enabled(self, enabled: bool) -> None:
        """Enable or disable XT500 grid charging."""
        if not enabled and self.state.xt500_charge_mode_enabled:
            self._xt500_reset_force_zero = True
        self.state.xt500_charge_mode_enabled = enabled
        if not enabled:
            self._xt500_reset_pending = True
            self._request_xt500_reset()
        self._notify_state_listeners()
        self._request_control_cycle()

    @callback
    def async_set_xt500_charge_power(self, value: float) -> None:
        """Set the XT500 grid charge power in watts."""
        self.config.xt500_charge_power = value
        self._notify_state_listeners()
        self._request_control_cycle()

    @property
    def has_inverter3(self) -> bool:
        """Return whether a third inverter (tower 2) is configured."""
        return self.config.inverter3.exists and not self.config.inverter3.is_xt500

    @property
    def has_inverter4(self) -> bool:
        """Return whether a fourth inverter (tower 2) is configured."""
        return self.config.inverter4.exists

    @property
    def inverter3_active(self) -> bool:
        """Return whether inverter 3 is currently active."""
        return self.config.inverter3.exists and self.state.inverter3_helper

    @property
    def inverter4_active(self) -> bool:
        """Return whether inverter 4 is currently active."""
        return self.config.inverter4.exists and self.state.inverter4_helper

    @property
    def inverter3_switch_on(self) -> bool:
        """Return the actual on/off state of the inverter 3 switch entity."""
        return self.config.inverter3.exists and self._is_on(
            self.config.inverter3.switch_entity
        )

    @property
    def inverter4_switch_on(self) -> bool:
        """Return the actual on/off state of the inverter 4 switch entity."""
        return self.config.inverter4.exists and self._is_on(
            self.config.inverter4.switch_entity
        )

    @property
    def inverter3_helper_enabled(self) -> bool:
        """Return the internal helper state for inverter 3."""
        return self.config.inverter3.exists and self.state.inverter3_helper

    @property
    def inverter4_helper_enabled(self) -> bool:
        """Return the internal helper state for inverter 4."""
        return self.config.inverter4.exists and self.state.inverter4_helper

    @property
    def inverter3_manual_enabled(self) -> bool:
        """Return whether inverter 3 is manually disabled."""
        return self.config.inverter3.exists and self.state.inverter3_manual

    @property
    def inverter4_manual_enabled(self) -> bool:
        """Return whether inverter 4 is manually disabled."""
        return self.config.inverter4.exists and self.state.inverter4_manual

    @property
    def inverter1_helper_enabled(self) -> bool:
        """Return the internal helper state for inverter 1."""
        return self.state.inverter1_helper

    @property
    def inverter2_helper_enabled(self) -> bool:
        """Return the internal helper state for inverter 2."""
        return self.config.inverter2.exists and self.state.inverter2_helper

    @property
    def inverter1_manual_enabled(self) -> bool:
        """Return whether inverter 1 is manually disabled."""
        return self.state.inverter1_manual

    @property
    def inverter2_manual_enabled(self) -> bool:
        """Return whether inverter 2 is manually disabled."""
        return self.config.inverter2.exists and self.state.inverter2_manual

    @property
    def automatic_enabled(self) -> bool:
        """Return whether automatic control is enabled."""
        return self.state.automatic_enabled

    @property
    def boost_enabled(self) -> bool:
        """Return the internal boost switch state."""
        return self.state.boost_enabled

    @property
    def bypass_tower1_enabled(self) -> bool:
        """Return whether bypass mode is enabled for tower 1."""
        return self.state.bypass_tower1_enabled

    @property
    def bypass_tower2_enabled(self) -> bool:
        """Return whether bypass mode is enabled for tower 2."""
        return self.state.bypass_tower2_enabled

    @property
    def deadband_min_value(self) -> float:
        """Return the active deadband minimum."""
        return self.config.deadband_min

    @property
    def deadband_max_value(self) -> float:
        """Return the active deadband maximum."""
        return self.config.deadband_max

    @property
    def deye_correction_factor_value(self) -> float:
        """Return the Deye correction factor in percent."""
        return self.config.deye_correction_factor

    @property
    def offset_value(self) -> float:
        """Return the active offset value."""
        return self.config.offset

    @property
    def start_bypass_tower1_value(self) -> float:
        """Return the configured bypass start value for tower 1."""
        return self.config.start_bypass_tower1

    @property
    def start_bypass_tower2_value(self) -> float:
        """Return the configured bypass start value for tower 2."""
        return self.config.start_bypass_tower2

    @property
    def max_power_bypass_tower1_value(self) -> float:
        """Return the bypass power limit for tower 1."""
        return min(
            self.config.max_power_bypass_tower1,
            self.max_power_bypass_tower1_limit_value,
        )

    @property
    def max_power_bypass_tower1_limit_value(self) -> float:
        """Return tower 1's total rated inverter power."""
        return max(
            1.0,
            sum(
                inverter.rated_power
                for inverter in (self.config.inverter1, self.config.inverter2)
                if inverter.exists
            ),
        )

    @property
    def max_power_bypass_tower2_value(self) -> float:
        """Return the bypass power limit for tower 2."""
        return min(
            self.config.max_power_bypass_tower2,
            self.max_power_bypass_tower2_limit_value,
        )

    @property
    def max_power_bypass_tower2_limit_value(self) -> float:
        """Return tower 2's total rated inverter power."""
        return max(
            1.0,
            sum(
                inverter.rated_power
                for inverter in (self.config.inverter3, self.config.inverter4)
                if inverter.exists
            ),
        )

    @property
    def charge_limit_start_value(self) -> float:
        """Return the active charge start limit for tower 1."""
        return self.config.charge_limit_start

    @property
    def charge_limit_start_2_value(self) -> float:
        """Return the active charge start limit for tower 2."""
        return self.config.charge_limit_start_2

    @property
    def max_power_inverter_value(self) -> float:
        """Return the active maximum inverter power."""
        return min(self.config.max_power_inverter, self.max_power_inverter_limit_value)

    @property
    def max_power_inverter_limit_value(self) -> float:
        """Return the configured upper limit for the max power number entity."""
        return self.config.max_power_inverter_limit

    @property
    def min_power_inverter_value(self) -> float:
        """Return the active minimum inverter power."""
        return min(self.config.min_power_inverter, self.min_power_inverter_limit_value)

    @property
    def min_power_inverter_limit_value(self) -> float:
        """Return the configured upper limit for the min power number entity."""
        return self.config.min_power_inverter_limit

    @callback
    def async_set_boost_enabled(self, enabled: bool) -> None:
        """Set the internal boost switch state."""
        if enabled and not self.state.automatic_enabled:
            return
        self.state.boost_enabled = enabled
        self._notify_state_listeners()
        self._request_control_cycle()

    @callback
    def async_set_bypass_tower1_enabled(self, enabled: bool) -> None:
        """Set the bypass switch state for tower 1."""
        self.state.bypass_tower1_enabled = enabled
        if not enabled:
            self.state.bypass_tower1_active = False
        self._notify_state_listeners()
        self._request_control_cycle()

    @callback
    def async_set_bypass_tower2_enabled(self, enabled: bool) -> None:
        """Set the bypass switch state for tower 2."""
        self.state.bypass_tower2_enabled = enabled
        if not enabled:
            self.state.bypass_tower2_active = False
        self._notify_state_listeners()
        self._request_control_cycle()

    @callback
    def async_set_automatic_enabled(self, enabled: bool) -> None:
        """Enable or disable the automatic control loop."""
        reset_xt500 = not enabled and self.has_xt500
        self.state.automatic_enabled = enabled
        self._rerun_requested = False
        if not enabled:
            self._cycle_cancelled = True
            self._set_tower_active_latch(1, False)
            self._set_tower_active_latch(2, False)
            self._set_xt500_active_latch(False)
            if reset_xt500:
                self.state.xt500_charge_mode_enabled = False
                self._xt500_reset_pending = True
                self._xt500_reset_force_zero = True
            self.state.boost_enabled = False
            self.state.inverter1_helper = False
            self.state.inverter2_helper = False
            self.state.inverter3_helper = False
            self.state.inverter4_helper = False
            self.state.integral = 0.0
            self.state.last_target = 0.0
            self.state.last_error = 0.0
            self.state.last_grid_power = 0.0
            self.state.deadband_filtered_error = 0.0
            self.state.deadband_state = "neutral"
            self.state.system_state = "inactive"
            self.state.system_state_tower1 = "inactive"
            self.state.system_state_tower2 = "inactive"
            self.state.system_state_xt500 = "inactive"
            self.state.hold_until = 0.0
            if reset_xt500:
                self._request_xt500_reset()
        self._notify_state_listeners()
        if enabled:
            self._request_control_cycle()

    @callback
    def async_set_deadband_min(self, value: float) -> None:
        """Set the active deadband minimum."""
        self.config.deadband_min = value
        self._notify_state_listeners()
        self._request_control_cycle()

    @callback
    def async_set_deadband_max(self, value: float) -> None:
        """Set the active deadband maximum."""
        self.config.deadband_max = value
        self._notify_state_listeners()
        self._request_control_cycle()

    @callback
    def async_set_deye_correction_factor(self, value: float) -> None:
        """Set the Deye output correction factor in percent."""
        self.config.deye_correction_factor = value
        self._notify_state_listeners()
        self._request_control_cycle()

    @callback
    def async_set_offset(self, value: float) -> None:
        """Set the active offset value."""
        self.config.offset = value
        self._notify_state_listeners()
        self._request_control_cycle()

    @callback
    def async_set_start_bypass_tower1(self, value: float) -> None:
        """Set the bypass start value for tower 1."""
        self.config.start_bypass_tower1 = value
        self._notify_state_listeners()
        self._request_control_cycle()

    @callback
    def async_set_start_bypass_tower2(self, value: float) -> None:
        """Set the bypass start value for tower 2."""
        self.config.start_bypass_tower2 = value
        self._notify_state_listeners()
        self._request_control_cycle()

    @callback
    def async_set_max_power_bypass_tower1(self, value: float) -> None:
        """Set tower 1's maximum bypass power."""
        self.config.max_power_bypass_tower1 = min(
            max(1.0, value), self.max_power_bypass_tower1_limit_value
        )
        self._notify_state_listeners()
        self._request_control_cycle()

    @callback
    def async_set_max_power_bypass_tower2(self, value: float) -> None:
        """Set tower 2's maximum bypass power."""
        self.config.max_power_bypass_tower2 = min(
            max(1.0, value), self.max_power_bypass_tower2_limit_value
        )
        self._notify_state_listeners()
        self._request_control_cycle()

    @callback
    def async_set_charge_limit_start(self, value: float) -> None:
        """Set the active charge start limit for tower 1."""
        self.config.charge_limit_start = value
        self._notify_state_listeners()
        self._request_control_cycle()

    @callback
    def async_set_charge_limit_start_2(self, value: float) -> None:
        """Set the active charge start limit for tower 2."""
        self.config.charge_limit_start_2 = value
        self._notify_state_listeners()
        self._request_control_cycle()

    @callback
    def async_set_max_power_inverter(self, value: float) -> None:
        """Set the active maximum inverter power."""
        self.config.max_power_inverter = value
        self._notify_state_listeners()
        self._request_control_cycle()

    @callback
    def async_set_min_power_inverter(self, value: float) -> None:
        """Set the active minimum inverter power."""
        self.config.min_power_inverter = value
        self._notify_state_listeners()
        self._request_control_cycle()

    @callback
    def async_set_inverter1_helper(self, enabled: bool) -> None:
        """Set the internal helper state for inverter 1."""
        self.state.inverter1_helper = enabled
        self._notify_state_listeners()
        self._request_control_cycle()

    @callback
    def async_set_inverter2_helper(self, enabled: bool) -> None:
        """Set the internal helper state for inverter 2."""
        if not self.config.inverter2.exists:
            return
        self.state.inverter2_helper = enabled
        self._notify_state_listeners()
        self._request_control_cycle()

    @callback
    def async_set_inverter1_manual(self, enabled: bool) -> None:
        """Enable or disable manual mode for inverter 1."""
        self.state.inverter1_manual = enabled
        self._notify_state_listeners()
        self._request_control_cycle()

    @callback
    def async_set_inverter2_manual(self, enabled: bool) -> None:
        """Enable or disable manual mode for inverter 2."""
        if not self.config.inverter2.exists:
            return
        self.state.inverter2_manual = enabled
        self._notify_state_listeners()
        self._request_control_cycle()

    @callback
    def async_set_inverter3_helper(self, enabled: bool) -> None:
        """Set the internal helper state for inverter 3."""
        if not self.config.inverter3.exists:
            return
        self.state.inverter3_helper = enabled
        self._notify_state_listeners()
        self._request_control_cycle()

    @callback
    def async_set_inverter4_helper(self, enabled: bool) -> None:
        """Set the internal helper state for inverter 4."""
        if not self.config.inverter4.exists:
            return
        self.state.inverter4_helper = enabled
        self._notify_state_listeners()
        self._request_control_cycle()

    @callback
    def async_set_inverter3_manual(self, enabled: bool) -> None:
        """Enable or disable manual mode for inverter 3."""
        if not self.config.inverter3.exists:
            return
        self.state.inverter3_manual = enabled
        self._notify_state_listeners()
        self._request_control_cycle()

    @callback
    def async_set_inverter4_manual(self, enabled: bool) -> None:
        """Enable or disable manual mode for inverter 4."""
        if not self.config.inverter4.exists:
            return
        self.state.inverter4_manual = enabled
        self._notify_state_listeners()
        self._request_control_cycle()

    @callback
    def _request_control_cycle(self) -> None:
        """Request a control cycle if automatic mode is enabled."""
        if self._stopped or not self._started or not self.state.automatic_enabled:
            return
        self.hass.async_create_task(self._run_control_cycle())

    def _control_cycle_cancelled(self) -> bool:
        """Return whether the current control cycle must stop."""
        return (
            self._stopped or not self.state.automatic_enabled or self._cycle_cancelled
        )

    @callback
    def _start_after_bootstrap(self, _hass: HomeAssistant) -> None:
        """Allow control cycles once Home Assistant has started."""
        self._start_unsub = None
        if not self._stopped:
            self._started = True
            self._request_xt500_reset()
            self._request_control_cycle()

    @callback
    def _request_xt500_reset(self) -> None:
        """Schedule a pending XT500 reset once the controller is started."""
        if (
            self._stopped
            or not self._started
            or not self._xt500_reset_pending
            or self._xt500_reset_scheduled
            or self.state.xt500_charge_mode_enabled
        ):
            return
        self._xt500_reset_scheduled = True
        self.hass.async_create_task(self._async_retry_xt500_reset())

    async def _async_retry_xt500_reset(self) -> None:
        """Retry a pending reset without overlapping the control cycle."""
        try:
            async with self._lock:
                if not self._stopped and not self.state.xt500_charge_mode_enabled:
                    await self._async_reset_xt500_charge_setpoint()
        finally:
            self._xt500_reset_scheduled = False

    def _helper_state_for(self, inverter: InverterConfig) -> bool:
        """Return the internal helper state for an inverter."""
        if inverter is self.config.inverter1:
            return self.state.inverter1_helper
        if inverter is self.config.inverter2:
            return self.state.inverter2_helper
        if inverter is self.config.inverter3:
            return self.state.inverter3_helper
        return self.state.inverter4_helper

    def _is_manual(self, inverter: InverterConfig) -> bool:
        """Return whether the inverter is user-disabled via the manual switch."""
        if inverter is self.config.inverter1:
            return self.state.inverter1_manual
        if inverter is self.config.inverter2:
            return self.config.inverter2.exists and self.state.inverter2_manual
        if inverter is self.config.inverter3:
            return self.config.inverter3.exists and self.state.inverter3_manual
        return self.config.inverter4.exists and self.state.inverter4_manual

    def _set_helper_state_for(self, inverter: InverterConfig, enabled: bool) -> None:
        """Set the internal helper state for an inverter."""
        if inverter is self.config.inverter1:
            self.state.inverter1_helper = enabled
        elif inverter is self.config.inverter2 and self.config.inverter2.exists:
            self.state.inverter2_helper = enabled
        elif inverter is self.config.inverter3 and self.config.inverter3.exists:
            self.state.inverter3_helper = enabled
        elif inverter is self.config.inverter4 and self.config.inverter4.exists:
            self.state.inverter4_helper = enabled

    @callback
    def _update_full_charge_timestamps(self) -> None:
        """Store the time a tower reaches or leaves 100% SOC."""
        towers = [(1, self.config.avg_battery_soc)]
        if self.config.tower2_enabled:
            towers.append((2, self.config.avg_battery_soc_2))
        for tower, soc_entity in towers:
            if not self._is_state_available(soc_entity):
                continue
            full = self._get_float(soc_entity) >= 100
            previous = self._tower_full.get(tower)
            self._tower_full[tower] = full
            if previous is None:
                if not full or getattr(self.config, f"last_full_charge_tower{tower}"):
                    continue
            elif previous == full:
                continue
            now = dt_util.utcnow()
            setattr(self.config, f"last_full_charge_tower{tower}", now)
            if self._persist_option:
                self._persist_option(f"last_full_charge_tower{tower}", now.isoformat())
            self._notify_state_listeners()

    @callback
    def _handle_interval(self, _now: datetime) -> None:
        """Handle the periodic trigger."""
        self._request_xt500_reset()
        if not self.state.automatic_enabled:
            return
        self._schedule_run(immediate=True)

    @callback
    def _handle_state_change(self, event: Event[EventStateChangedData]) -> None:
        """Handle relevant entity changes."""
        self._update_full_charge_timestamps()
        self._request_xt500_reset()
        if not self.state.automatic_enabled:
            return
        self._schedule_run(immediate=False)

    @callback
    def _schedule_run(self, immediate: bool) -> None:
        """Debounce control cycle execution."""
        if self._stopped or not self._started:
            return
        if immediate:
            self.hass.async_create_task(self._run_control_cycle())
            return

        if self._debounce_unsub:
            return

        self._debounce_unsub = async_call_later(
            self.hass,
            UPDATE_DEBOUNCE,
            self._debounced_run,
        )

    @callback
    def _debounced_run(self, _now: datetime) -> None:
        """Run a delayed control cycle."""
        self._debounce_unsub = None
        self._request_control_cycle()

    async def _run_control_cycle(self) -> None:
        """Ensure only one control cycle runs at a time."""
        if self._stopped or not self._started or not self.state.automatic_enabled:
            return
        if self._lock.locked():
            self._rerun_requested = True
            return

        async with self._lock:
            while not self._stopped and self.state.automatic_enabled:
                self._cycle_cancelled = False
                self._rerun_requested = False
                if (
                    self._xt500_reset_pending
                    and not self.state.xt500_charge_mode_enabled
                ):
                    await self._async_reset_xt500_charge_setpoint()
                global_missing = self._missing_global_inputs()
                towers = (1, 2) if self.config.tower2_enabled else (1,)
                tower_missing = {
                    tower: self._missing_tower_inputs(tower) for tower in towers
                }
                if (
                    2 in tower_missing
                    and self._xt500_reset_pending
                    and not self.state.xt500_charge_mode_enabled
                ):
                    tower_missing[2] += (self.config.xt500_grid_power_setpoint_entity,)
                missing_inputs = global_missing + tuple(
                    item for tower in towers for item in tower_missing[tower]
                )
                self._unavailable_towers = {
                    tower for tower in towers if global_missing or tower_missing[tower]
                }
                if missing_inputs:
                    if missing_inputs != self._missing_inputs:
                        _LOGGER.warning(
                            "Required control inputs unavailable: %s",
                            ", ".join(missing_inputs),
                        )
                    self._missing_inputs = missing_inputs
                    for tower in self._unavailable_towers:
                        await self._async_stop_for_missing_inputs(tower)
                        for inverter in self._tower_inverters(tower):
                            self._set_helper_state_for(inverter, False)
                        if tower == 1:
                            self.state.system_state_tower1 = "failure"
                        else:
                            self.state.system_state_tower2 = "failure"
                            if self.has_xt500:
                                self.state.system_state_xt500 = "failure"
                else:
                    self._missing_inputs = ()
                if not self._control_cycle_cancelled() and len(
                    self._unavailable_towers
                ) < len(towers):
                    await self._async_control_cycle()
                self._notify_state_listeners()
                if not self._rerun_requested and not self._cycle_cancelled:
                    break

    def _missing_global_inputs(self) -> tuple[str, ...]:
        """Return unavailable inputs required by every tower."""
        missing = []
        if not math.isfinite(
            self._get_float(self.config.power_sensor_entity, math.nan)
        ):
            missing.append(self.config.power_sensor_entity)
        if not self.hass.services.has_service("number", "set_value"):
            missing.append("number.set_value")
        return tuple(missing)

    def _tower_inverters(self, tower: int) -> tuple[InverterConfig, InverterConfig]:
        """Return the configured inverters belonging to a tower."""
        if tower == 1:
            return self.config.inverter1, self.config.inverter2
        return self.config.inverter3, self.config.inverter4

    def _inverter_tower_unavailable(self, inverter: InverterConfig) -> bool:
        """Return whether the inverter's tower is unavailable."""
        tower = 1 if any(inverter is item for item in self._tower_inverters(1)) else 2
        return tower in self._unavailable_towers

    def _missing_tower_inputs(self, tower: int) -> tuple[str, ...]:
        """Return inputs and services required by one tower."""
        if tower == 1:
            entities = [
                self.config.avg_battery_soc,
                self.config.discharge_limit_a,
                self.config.discharge_limit_b,
            ]
            bypass_enabled = self.state.bypass_tower1_enabled
            input_power = self.config.input_power_entity_tower1
            ev_enabled = self.config.ev3600_tower1_enabled
            ev_switch = self.config.ev3600_charge_mode_tower1
            ev_power = self.config.ev3600_charge_power_tower1
        else:
            entities = [
                self.config.avg_battery_soc_2,
                self.config.discharge_limit_a_2,
                self.config.discharge_limit_b_2,
            ]
            bypass_enabled = self.state.bypass_tower2_enabled
            input_power = (
                self.config.xt500_pv_input_power_entity
                if self.has_xt500
                else self.config.input_power_entity_tower2
            )
            ev_enabled = self.config.ev3600_tower2_enabled
            ev_switch = self.config.ev3600_charge_mode_tower2
            ev_power = self.config.ev3600_charge_power_tower2
        if tower == 2 and self.has_xt500:
            entities.extend(
                (
                    self.config.xt500_soc_entity,
                    self.config.xt500_discharge_limit_entity,
                    self.config.xt500_max_inverter_power_setpoint_entity,
                )
            )
        if bypass_enabled and input_power:
            entities.append(input_power)
        switches = []
        if ev_enabled:
            switches.append(ev_switch)
            entities.append(ev_power)
        inverters = tuple(
            inverter
            for inverter in self._tower_inverters(tower)
            if inverter.exists and not self._is_manual(inverter)
        )
        entities.extend(
            inverter.control_entity for inverter in inverters if inverter.control_entity
        )
        entities.extend(
            inverter.power_sensor_entity
            for inverter in inverters
            if not inverter.is_deye and inverter.power_sensor_entity
        )
        missing = [
            entity
            for entity in entities
            if not math.isfinite(self._get_float(entity, math.nan))
        ]
        missing.extend(
            entity for entity in switches if not self._is_state_available(entity)
        )
        missing.extend(
            inverter.switch_entity
            for inverter in inverters
            if inverter.switch_entity
            and not self._is_state_available(inverter.switch_entity)
        )
        if any(inverter.switch_entity for inverter in inverters):
            missing.extend(
                f"switch.{service}"
                for service in ("turn_on", "turn_off")
                if not self.hass.services.has_service("switch", service)
            )
        return tuple(missing)

    async def _async_stop_for_missing_inputs(self, tower: int | None = None) -> None:
        """Try to stop controllable inverters while required inputs are missing."""
        towers = (tower,) if tower is not None else (1, 2)
        for inverter in (
            inverter
            for tower_number in towers
            for inverter in self._tower_inverters(tower_number)
        ):
            if not inverter.exists or self._is_manual(inverter):
                continue
            if (
                inverter.control_entity
                and self._is_state_available(inverter.control_entity)
                and self.hass.services.has_service("number", "set_value")
            ):
                safe_value = MIN_APSYSTEMS_POWER_SINGLE if inverter.is_apsystems else 0
                if self._get_float(inverter.control_entity, math.nan) != safe_value:
                    try:
                        await self.hass.services.async_call(
                            "number",
                            "set_value",
                            {"entity_id": inverter.control_entity, "value": safe_value},
                            blocking=True,
                        )
                    except HomeAssistantError:
                        _LOGGER.exception("Unable to reset %s", inverter.control_entity)
            if (
                inverter.switch_entity
                and self._is_on(inverter.switch_entity)
                and self.hass.services.has_service("switch", "turn_off")
            ):
                try:
                    await self.hass.services.async_call(
                        "switch",
                        "turn_off",
                        {"entity_id": inverter.switch_entity},
                        blocking=True,
                    )
                except HomeAssistantError:
                    _LOGGER.exception("Unable to turn off %s", inverter.switch_entity)

    async def _async_control_cycle(self) -> None:
        """Execute one full control cycle."""
        self._update_bypass_state()
        if (
            self.state.xt500_charge_mode_enabled
            and self.has_xt500
            and self._get_float(self.config.xt500_soc_entity) >= 100
        ):
            self.state.xt500_charge_mode_enabled = False
            self._xt500_reset_pending = True
            self._xt500_reset_force_zero = True
        if (
            self.has_xt500
            and self._xt500_reset_pending
            and not self.state.xt500_charge_mode_enabled
        ):
            await self._async_reset_xt500_charge_setpoint()
            if self._xt500_reset_pending:
                self._unavailable_towers.add(2)
        if self._control_cycle_cancelled():
            return
        self.state.system_state_xt500 = self._calculate_xt500_system_state()
        if self.config.inverter3.is_xt500:
            self.state.inverter3_helper = self.state.system_state_xt500 in {
                "active",
                "bypass",
            }
            if self.state.system_state_xt500 == "charge":
                await self._async_apply_xt500_charge()

        if self._control_cycle_cancelled():
            return
        started_any = await self._async_start_inverters_if_needed()
        if self._control_cycle_cancelled():
            return
        if started_any:
            self.state.integral = 0.0
            self.state.last_error = 0.0
            self.state.last_target = 0.0

        previous_state = self.state.system_state
        new_state = self._calculate_system_state()
        (
            self.state.system_state_tower1,
            self.state.system_state_tower2,
        ) = self._calculate_tower_states()
        if 1 in self._unavailable_towers:
            self.state.system_state_tower1 = "failure"
        if 2 in self._unavailable_towers:
            self.state.system_state_tower2 = "failure"

        if new_state != previous_state:
            await self._apply_protection_state(new_state)
            if self._control_cycle_cancelled():
                return
            self.state.system_state = new_state

        if self.state.system_state in {
            "soc_low",
            "inv_off",
            "failure",
            "both_manual",
        }:
            self.state.boost_enabled = False
            await self._ensure_safe_outputs()
            await self._async_apply_ev3600_protection()
            return

        bypass_uses_pid = self._bypass_requires_pid()
        boost_on = self.state.boost_enabled and not bypass_uses_pid

        if not boost_on:
            self._update_deadband_state()

        if (
            self.state.deadband_state == "neutral"
            and not boost_on
            and not bypass_uses_pid
        ):
            self.state.integral = round(self.state.integral * 0.98, 2)
            await self._async_apply_bypass()
            await self._async_apply_tower_safety()
            await self._async_apply_ev3600_protection()
            return

        if boost_on:
            await self._async_apply_boost()
            if self._control_cycle_cancelled():
                return
            await self._async_apply_bypass()
            await self._async_apply_tower_safety()
            await self._async_apply_ev3600_protection()
            await asyncio.sleep(BOOST_POST_CYCLE_DELAY)
            return

        await self._async_apply_pid()
        if self._control_cycle_cancelled():
            return
        await self._async_apply_bypass()
        await self._async_apply_tower_safety()
        await self._async_apply_ev3600_protection()
        await asyncio.sleep(PID_POST_CYCLE_DELAY)

    def _ev3600_charging(self, tower: int) -> bool:
        """Return whether EV3600 is actively charging from the selected tower."""
        if tower == 1:
            enabled = self.config.ev3600_tower1_enabled
            switch_entity = self.config.ev3600_charge_mode_tower1
            power_entity = self.config.ev3600_charge_power_tower1
        else:
            enabled = self.config.tower2_enabled and self.config.ev3600_tower2_enabled
            switch_entity = self.config.ev3600_charge_mode_tower2
            power_entity = self.config.ev3600_charge_power_tower2
        return (
            enabled and self._is_on(switch_entity) and self._get_float(power_entity) > 0
        )

    async def _async_apply_ev3600_protection(self) -> None:
        """Shut down inverters in towers that are actively charging an EV."""
        if self._ev3600_charging(1):
            await self._async_shutdown_tower_inverters(
                (self.config.inverter1, self.config.inverter2)
            )
        if self._ev3600_charging(2):
            await self._async_shutdown_tower_inverters(
                (self.config.inverter3, self.config.inverter4)
            )

    async def _async_shutdown_tower_inverters(
        self, inverters: tuple[InverterConfig, InverterConfig]
    ) -> None:
        """Set a tower's inverter outputs to zero and turn them off."""
        for inverter in inverters:
            if inverter.exists:
                await self._async_shutdown_inverter(inverter)

    async def _async_apply_bypass(self) -> None:
        """Set active bypass towers to their maximum inverter output."""
        if self.state.bypass_tower1_active and not self._bypass_tower_requires_pid(1):
            await self._async_apply_bypass_to_inverters(
                (self.config.inverter1, self.config.inverter2),
                self.config.input_power_entity_tower1,
                self.max_power_bypass_tower1_value,
            )
        if self.state.bypass_tower2_active and not self._bypass_tower_requires_pid(2):
            if self.config.inverter3.is_xt500:
                await self._async_apply_xt500_bypass()
            else:
                await self._async_apply_bypass_to_inverters(
                    (self.config.inverter3, self.config.inverter4),
                    self.config.input_power_entity_tower2,
                    self.max_power_bypass_tower2_value,
                )

    async def _async_apply_xt500_charge(self) -> None:
        """Write the configured charge power to the XT500 grid power setpoint."""
        if self._control_cycle_cancelled() or not self.state.xt500_charge_mode_enabled:
            return
        entity_id = self.config.xt500_grid_power_setpoint_entity
        value = int(self.config.xt500_charge_power)
        if math.fabs(value - self._get_float(entity_id)) <= XT500_HYSTERESIS:
            return
        self._xt500_reset_pending = True
        self._xt500_reset_force_zero = True
        await self.hass.services.async_call(
            "number",
            "set_value",
            {"entity_id": entity_id, "value": value},
            blocking=True,
        )

    async def _async_reset_xt500_charge_setpoint(self) -> None:
        """Reset the XT500 grid setpoint when leaving charge mode."""
        entity_id = self.config.xt500_grid_power_setpoint_entity
        current = self._get_float(entity_id, math.nan)
        if not entity_id or not math.isfinite(current):
            return
        if current < 0 or self._xt500_reset_force_zero:
            if not self.hass.services.has_service("number", "set_value"):
                return
            try:
                await self.hass.services.async_call(
                    "number",
                    "set_value",
                    {"entity_id": entity_id, "value": 0},
                    blocking=True,
                )
            except HomeAssistantError:
                _LOGGER.exception("Unable to reset XT500 charge setpoint")
                return
        self._xt500_reset_pending = False
        self._xt500_reset_force_zero = False

    async def _async_apply_xt500_bypass(self) -> None:
        """Set the single XT500 inverter to the PV input power within its limits."""
        max_setpoint = max(
            0.0, self._get_float(self.config.xt500_max_inverter_power_setpoint_entity)
        )
        await self._async_apply_bypass_to_inverters(
            (self.config.inverter3,),
            self.config.xt500_pv_input_power_entity,
            min(self.max_power_bypass_tower2_value, max_setpoint),
        )

    def _bypass_requires_pid(self) -> bool:
        """Return whether an active bypass tower needs normal PID regulation."""
        return self._bypass_tower_requires_pid(1) or self._bypass_tower_requires_pid(2)

    def _bypass_tower_requires_pid(self, tower: int) -> bool:
        """Return whether a tower's input limit prevents its bypass target."""
        if tower == 1:
            if not self.state.bypass_tower1_active:
                return False
            inverters: tuple[InverterConfig, ...] = (
                self.config.inverter1,
                self.config.inverter2,
            )
            input_power_entity = self.config.input_power_entity_tower1
        else:
            if not self.state.bypass_tower2_active:
                return False
            if self.config.inverter3.is_xt500:
                inverters = (self.config.inverter3,)
                input_power_entity = self.config.xt500_pv_input_power_entity
            else:
                inverters = (self.config.inverter3, self.config.inverter4)
                input_power_entity = self.config.input_power_entity_tower2

        if not input_power_entity:
            return False

        active_inverters = [
            inverter
            for inverter in inverters
            if inverter.exists
            and not self._is_manual(inverter)
            and self._helper_state_for(inverter)
        ]
        if not active_inverters:
            return False

        running_at_maximum = all(
            self._current_inverter_power(inverter, True) >= inverter.rated_power - 1
            for inverter in active_inverters
        )
        if running_at_maximum:
            return False

        active_system_power = sum(
            self._current_inverter_power(inverter, self._helper_state_for(inverter))
            for inverter in (
                self.config.inverter1,
                self.config.inverter2,
                self.config.inverter3,
                self.config.inverter4,
            )
        )
        grid_power = (
            self._get_float(self.config.power_sensor_entity) - self.config.offset
        )
        required_power_to_zero = max(0.0, active_system_power + grid_power)
        required_power = min(
            required_power_to_zero,
            self.max_power_inverter_value,
        )
        return self._get_float(input_power_entity) < required_power

    def _update_bypass_state(self) -> None:
        """Update the tower bypass states with their start hysteresis."""
        self.state.bypass_tower1_active = self._update_tower_bypass_state(
            self.state.bypass_tower1_enabled,
            self.state.bypass_tower1_active,
            self._get_float(self.config.avg_battery_soc),
            self.start_bypass_tower1_value,
        )
        if self.config.tower2_enabled:
            tower2_soc = (
                self._get_float(self.config.xt500_soc_entity)
                if self.config.tower2_storage_type == "xt500"
                else self._get_float(self.config.avg_battery_soc_2)
            )
            self.state.bypass_tower2_active = self._update_tower_bypass_state(
                self.state.bypass_tower2_enabled,
                self.state.bypass_tower2_active,
                tower2_soc,
                self.start_bypass_tower2_value,
            )
        else:
            self.state.bypass_tower2_active = False

    def _update_tower_bypass_state(
        self, enabled: bool, active: bool, soc: float, start_bypass: float
    ) -> bool:
        """Return a tower bypass state using its configured hysteresis."""
        if not enabled:
            return False
        if active:
            return soc > start_bypass - self.config.bypass_hysteresis
        return soc >= start_bypass

    async def _async_apply_bypass_to_inverters(
        self,
        inverters: tuple[InverterConfig, ...],
        input_power_entity: str,
        max_power: float | None = None,
    ) -> None:
        """Split tower input power across its active inverters for bypass."""
        active_inverters = [
            inverter
            for inverter in inverters
            if inverter.exists
            and not self._is_manual(inverter)
            and self._helper_state_for(inverter)
        ]
        total_rated_power = sum(inverter.rated_power for inverter in active_inverters)
        if not active_inverters or total_rated_power <= 0:
            return

        previous_tower_target = sum(
            self._inverter_output_setpoint_power(inverter)
            for inverter in active_inverters
        )
        target_power = min(
            max(
                0.0,
                self._get_float(input_power_entity, default=total_rated_power),
            ),
            total_rated_power,
            max_power if max_power is not None else total_rated_power,
        )
        new_tower_target = 0.0
        for inverter in active_inverters:
            inverter_target = min(
                target_power * inverter.rated_power / total_rated_power,
                inverter.rated_power,
            )
            new_tower_target += inverter_target
            await self._async_set_inverter_output(
                inverter,
                inverter_target,
                deye_threshold=DEYE_BOOST_HYSTERESIS,
            )
        if self._stopped or self._cycle_cancelled:
            return
        self.state.last_target = max(
            0.0,
            self.state.last_target - previous_tower_target + new_tower_target,
        )

    def _inverter_output_setpoint_power(self, inverter: InverterConfig) -> float:
        """Return the inverter control entity's current setpoint in watts."""
        if not inverter.control_entity:
            return 0.0
        value = self._get_float(inverter.control_entity)
        if inverter.is_deye:
            return value / 100.0 * inverter.rated_power
        return value

    async def _async_apply_tower_safety(self) -> None:
        """Keep towers below their SOC limit at safe output values."""
        tower1_soc_low = self._tower_soc_low(1)
        tower2_soc_low = self.config.tower2_enabled and self._tower_soc_low(2)
        if tower1_soc_low:
            await self._async_apply_safe_to_inverters(
                (self.config.inverter1, self.config.inverter2)
            )
        if tower2_soc_low:
            await self._async_apply_safe_to_inverters(
                (self.config.inverter3, self.config.inverter4)
            )

    async def _async_apply_safe_to_inverters(
        self, inverters: tuple[InverterConfig, InverterConfig]
    ) -> None:
        """Set the non-manual inverters in one tower to safe output."""
        for inverter in inverters:
            if inverter.exists and not self._is_manual(inverter):
                await self._async_set_inverter_output(inverter, 0.0)

    def _tower_soc_low(self, tower: int) -> bool:
        """Return whether a tower is below its configured SOC limit."""
        if tower == 1:
            soc = self._get_float(self.config.avg_battery_soc)
            limit_a = self._get_float(self.config.discharge_limit_a)
            limit_b = self._get_float(self.config.discharge_limit_b)
        else:
            soc = self._get_float(self.config.avg_battery_soc_2)
            limit_a = self._get_float(self.config.discharge_limit_a_2)
            limit_b = self._get_float(self.config.discharge_limit_b_2)
        return soc <= max(limit_a, limit_b) + self.config.buffer_soc

    async def _async_start_inverters_if_needed(self) -> bool:
        """Start inverters when SOC is above the configured start limit."""
        started_any = False
        self._update_bk_active_latches()

        # Tower 1 — independent start check
        avg_soc = self._get_float(self.config.avg_battery_soc)
        limit_a = self._get_float(self.config.discharge_limit_a)
        limit_b = self._get_float(self.config.discharge_limit_b)
        if not self._ev3600_charging(1) and (
            getattr(self.config, "tower1_active_latch", False)
            and avg_soc > max(limit_a, limit_b) + self.config.buffer_soc
        ):
            started_any |= await self._async_start_single_inverter(
                self.config.inverter1
            )
            if self.config.inverter2.exists:
                started_any |= await self._async_start_single_inverter(
                    self.config.inverter2
                )

        # Tower 2 — independent start check
        if self.config.tower2_enabled:
            avg_soc_2 = self._get_float(self.config.avg_battery_soc_2)
            limit_a2 = self._get_float(self.config.discharge_limit_a_2)
            limit_b2 = self._get_float(self.config.discharge_limit_b_2)
            if not self._ev3600_charging(2) and (
                self.config.tower2_storage_type != "xt500"
                and getattr(self.config, "tower2_active_latch", False)
                and avg_soc_2 > max(limit_a2, limit_b2) + self.config.buffer_soc
            ):
                if self.config.inverter3.exists:
                    started_any |= await self._async_start_single_inverter(
                        self.config.inverter3
                    )
                if self.config.inverter4.exists:
                    started_any |= await self._async_start_single_inverter(
                        self.config.inverter4
                    )

        return started_any

    def _update_bk_active_latches(self) -> None:
        """Persist BK feed-in eligibility until each tower reaches its cutoff."""
        tower1_inputs = (
            self.config.avg_battery_soc,
            self.config.discharge_limit_a,
            self.config.discharge_limit_b,
        )
        if all(
            math.isfinite(self._get_float(entity, math.nan)) for entity in tower1_inputs
        ):
            soc = self._get_float(self.config.avg_battery_soc)
            discharge_limit = max(
                self._get_float(self.config.discharge_limit_a),
                self._get_float(self.config.discharge_limit_b),
            )
            if soc <= discharge_limit + self.config.buffer_soc:
                self._set_tower_active_latch(1, False)
            elif soc >= self.charge_limit_start_value:
                self._set_tower_active_latch(1, True)

        if (
            not self.config.tower2_enabled
            or self.config.tower2_storage_type == "xt500"
            or 2 in self._unavailable_towers
        ):
            return
        tower2_inputs = (
            self.config.avg_battery_soc_2,
            self.config.discharge_limit_a_2,
            self.config.discharge_limit_b_2,
        )
        if not all(
            math.isfinite(self._get_float(entity, math.nan)) for entity in tower2_inputs
        ):
            return
        soc_2 = self._get_float(self.config.avg_battery_soc_2)
        discharge_limit_2 = max(
            self._get_float(self.config.discharge_limit_a_2),
            self._get_float(self.config.discharge_limit_b_2),
        )
        if soc_2 <= discharge_limit_2 + self.config.buffer_soc:
            self._set_tower_active_latch(2, False)
        elif soc_2 >= self.config.charge_limit_start_2:
            self._set_tower_active_latch(2, True)

    def _set_tower_active_latch(self, tower: int, active: bool) -> None:
        """Update and persist one BK tower's feed-in eligibility."""
        key = f"tower{tower}_active_latch"
        if getattr(self.config, key, False) == active:
            return
        setattr(self.config, key, active)
        if persist_option := getattr(self, "_persist_option", None):
            persist_option(key, active)

    async def _async_start_single_inverter(self, inverter: InverterConfig) -> bool:
        """Start one inverter if needed."""
        if self._control_cycle_cancelled():
            return False
        if not inverter.exists or not inverter.switch_entity:
            return False
        if self._inverter_tower_unavailable(inverter):
            return False
        if self._is_manual(inverter):
            return False
        if self._helper_state_for(inverter) and self._is_on(inverter.switch_entity):
            return False
        if not self._is_state_available(inverter.switch_entity):
            return False

        await self.hass.services.async_call(
            "switch",
            "turn_on",
            {"entity_id": inverter.switch_entity},
            blocking=True,
        )
        if self._control_cycle_cancelled():
            await self.hass.services.async_call(
                "switch",
                "turn_off",
                {"entity_id": inverter.switch_entity},
                blocking=True,
            )
            return False
        self._set_helper_state_for(inverter, True)
        return True

    def _manual_state_tower1(
        self,
        inv1_on: bool,
        inv1_manual: bool,
        inv2_exists: bool,
        inv2_on: bool,
        inv2_manual: bool,
    ) -> str | None:
        """Return the Tower 1 manual system state, or None if no manual state applies."""
        if not inv1_manual and not inv2_manual:
            return None
        if inv1_manual:
            if inv2_exists and inv2_manual:
                return "both_manual_tower1"
            if not inv2_exists:
                return "inv1_manual"
            return "inv1_manual_inv2_on" if inv2_on else "inv1_manual"
        return "inv2_manual_inv1_on" if inv1_on else "inv2_manual"

    def _manual_state_tower2(
        self,
        inv3_on: bool,
        inv3_exists: bool,
        inv3_manual: bool,
        inv4_exists: bool,
        inv4_on: bool,
        inv4_manual: bool,
    ) -> str | None:
        """Return the Tower 2 manual system state, or None if no manual state applies."""
        if not inv3_exists:
            return None
        if inv3_manual:
            if inv4_exists and inv4_manual:
                return "both_manual_tower2"
            if not inv4_exists:
                return "inv3_manual"
            return "inv3_manual_inv4_on" if inv4_on else "inv3_manual"
        if inv4_manual:
            return "inv4_manual_inv3_on" if inv3_on else "inv4_manual"
        return None

    def _calculate_system_state(self) -> str:
        """Calculate the current protection state."""
        # Tower 1 SOC check
        avg_soc = self._get_float(self.config.avg_battery_soc)
        limit_a = self._get_float(self.config.discharge_limit_a)
        limit_b = self._get_float(self.config.discharge_limit_b)
        soc1_low = 1 in self._unavailable_towers or avg_soc <= (
            max(limit_a, limit_b) + self.config.buffer_soc
        )

        # Tower 2 SOC check
        soc2_low = False
        if self.config.tower2_enabled:
            avg_soc_2 = self._get_float(self.config.avg_battery_soc_2)
            la2 = self._get_float(self.config.discharge_limit_a_2)
            lb2 = self._get_float(self.config.discharge_limit_b_2)
            soc2_low = 2 in self._unavailable_towers or avg_soc_2 <= (
                max(la2, lb2) + self.config.buffer_soc
            )

        if soc1_low and soc2_low:
            return "soc_low"
        if soc1_low:
            return "tower1_soc_low"
        if soc2_low:
            return "tower2_soc_low"

        inv1_manual = self._is_manual(self.config.inverter1)
        inv1_on = self.state.inverter1_helper
        inv2_exists = self.config.inverter2.exists
        inv2_manual = inv2_exists and self._is_manual(self.config.inverter2)
        inv2_on = self.state.inverter2_helper if inv2_exists else False

        inv3_exists = self.config.inverter3.exists
        inv3_manual = inv3_exists and self._is_manual(self.config.inverter3)
        inv3_on = self.state.inverter3_helper if inv3_exists else False
        inv4_exists = self.config.inverter4.exists
        inv4_manual = inv4_exists and self._is_manual(self.config.inverter4)
        inv4_on = self.state.inverter4_helper if inv4_exists else False

        # Both towers fully manual
        t1_all_manual = inv1_manual and (not inv2_exists or inv2_manual)
        t2_all_manual = inv3_exists and inv3_manual and (not inv4_exists or inv4_manual)
        if t1_all_manual and t2_all_manual:
            return "both_manual"

        # Per-tower manual states
        if t1_state := self._manual_state_tower1(
            inv1_on, inv1_manual, inv2_exists, inv2_on, inv2_manual
        ):
            return t1_state
        if t2_state := self._manual_state_tower2(
            inv3_on, inv3_exists, inv3_manual, inv4_exists, inv4_on, inv4_manual
        ):
            return t2_state

        # Normal operation states
        t1_on = inv1_on or inv2_on
        t2_on = inv3_on or inv4_on

        if not inv2_exists and not inv3_exists:
            return "inv_on" if inv1_on else "inv_off"

        if not inv3_exists:
            if not inv1_on and not inv2_on:
                return "inv_off"
            if inv1_on and inv2_on:
                return "inv_on"
            if inv1_on:
                return "inv1_on_inv2_failure"
            return "inv2_on_inv1_failure"

        t1_state = self._tower_state(inv1_on, inv2_on, inv2_exists)
        t2_state = self._tower_state(inv3_on, inv4_on, inv4_exists)

        if t1_state == "on" and t2_state == "on":
            return "inv_on"
        if t1_state == "off" and t2_state == "off":
            return "inv_off"
        if t1_state == "failure" or t2_state == "failure":
            return "failure"
        if t1_state == "partial_failure":
            return "inv1_on_inv2_failure" if inv1_on else "inv2_on_inv1_failure"
        if t2_state == "partial_failure":
            return "inv3_on_inv4_failure" if inv3_on else "inv4_on_inv3_failure"
        return "inv_on" if (t1_on or t2_on) else "inv_off"

    def _tower_state(self, wr_a_on: bool, wr_b_on: bool, has_wr_b: bool) -> str:
        """Return a simplified tower state string."""
        if not has_wr_b:
            return "on" if wr_a_on else "off"
        if wr_a_on and wr_b_on:
            return "on"
        if not wr_a_on and not wr_b_on:
            return "off"
        return "partial_failure"

    def _calculate_tower_states(self) -> tuple[str, str]:
        """Calculate the individual states for both inverter towers."""
        if self._ev3600_charging(1):
            tower1_state = "autolade_modus"
        elif self.state.bypass_tower1_active:
            tower1_state = "bypass"
        else:
            avg_soc = self._get_float(self.config.avg_battery_soc)
            limit_a = self._get_float(self.config.discharge_limit_a)
            limit_b = self._get_float(self.config.discharge_limit_b)
            if avg_soc <= max(limit_a, limit_b) + self.config.buffer_soc:
                tower1_state = "soc_low"
            else:
                inv1_manual = self._is_manual(self.config.inverter1)
                inv1_on = self.state.inverter1_helper
                inv2_exists = self.config.inverter2.exists
                inv2_manual = inv2_exists and self._is_manual(self.config.inverter2)
                inv2_on = self.state.inverter2_helper if inv2_exists else False
                tower1_state = self._manual_state_tower1(
                    inv1_on, inv1_manual, inv2_exists, inv2_on, inv2_manual
                ) or self._format_tower_state(
                    self._tower_state(inv1_on, inv2_on, inv2_exists),
                    inv1_on,
                    1,
                )

        if not self.config.tower2_enabled or not self.config.inverter3.exists:
            return tower1_state, "inactive"

        if self._ev3600_charging(2):
            return tower1_state, "autolade_modus"

        if self.state.bypass_tower2_active:
            return tower1_state, "bypass"

        avg_soc_2 = self._get_float(self.config.avg_battery_soc_2)
        limit_a_2 = self._get_float(self.config.discharge_limit_a_2)
        limit_b_2 = self._get_float(self.config.discharge_limit_b_2)
        if avg_soc_2 <= max(limit_a_2, limit_b_2) + self.config.buffer_soc:
            return tower1_state, "soc_low"

        inv3_manual = self._is_manual(self.config.inverter3)
        inv3_on = self.state.inverter3_helper
        inv4_exists = self.config.inverter4.exists
        inv4_manual = inv4_exists and self._is_manual(self.config.inverter4)
        inv4_on = self.state.inverter4_helper if inv4_exists else False
        tower2_state = self._manual_state_tower2(
            inv3_on,
            True,
            inv3_manual,
            inv4_exists,
            inv4_on,
            inv4_manual,
        ) or self._format_tower_state(
            self._tower_state(inv3_on, inv4_on, inv4_exists),
            inv3_on,
            3,
        )
        return tower1_state, tower2_state

    def _calculate_xt500_system_state(self) -> str:
        """Calculate the XT500 status from its SOC and tower settings."""
        if (
            not self.config.tower2_enabled
            or self.config.tower2_storage_type != "xt500"
            or not self.state.automatic_enabled
        ):
            return "inactive"

        if 2 in self._unavailable_towers:
            return "failure"
        if self.state.xt500_charge_mode_enabled:
            return "charge"
        soc = self._get_float(self.config.xt500_soc_entity)
        discharge_limit = self._get_float(self.config.xt500_discharge_limit_entity)
        stop_soc = discharge_limit + self.config.buffer_soc
        if soc <= stop_soc:
            self._set_xt500_active_latch(False)
            return "soc_low"
        if soc >= self.charge_limit_start_2_value:
            self._set_xt500_active_latch(True)
        if self.state.bypass_tower2_active:
            return "bypass"
        if getattr(self.config, "xt500_active_latch", False):
            return "active"
        return "standby"

    def _set_xt500_active_latch(self, active: bool) -> None:
        """Persist whether the XT500 has crossed its feed-in start threshold."""
        if getattr(self.config, "xt500_active_latch", False) == active:
            return
        self.config.xt500_active_latch = active
        if persist_option := getattr(self, "_persist_option", None):
            persist_option("xt500_active_latch", active)

    @staticmethod
    def _format_tower_state(
        state: str, first_inverter_on: bool, first_number: int
    ) -> str:
        """Convert a simplified tower state to its sensor state."""
        if state == "on":
            return "inv_on"
        if state == "off":
            return "inv_off"
        return (
            f"inv{first_number}_on_inv{first_number + 1}_failure"
            if first_inverter_on
            else f"inv{first_number + 1}_on_inv{first_number}_failure"
        )

    def _get_shutdown_targets(
        self, system_state: str
    ) -> list[tuple[InverterConfig, bool]]:
        """Return (inverter, only_if_running) pairs for a protection state.

        only_if_running=False: unconditional safety shutdown (e.g. soc_low).
        only_if_running=True:  shut down only if the controller started the inverter.
        """
        c = self.config
        all_inv = [
            i for i in (c.inverter1, c.inverter2, c.inverter3, c.inverter4) if i.exists
        ]
        t1_inv = [i for i in (c.inverter1, c.inverter2) if i.exists]
        t2_inv = [i for i in (c.inverter3, c.inverter4) if i.exists]
        match system_state:
            case "soc_low" | "failure":
                return [(i, False) for i in all_inv]
            case "inv_off":
                return [(i, True) for i in all_inv]
            case "tower1_soc_low":
                return [(i, True) for i in t1_inv]
            case "tower2_soc_low":
                return [(i, True) for i in t2_inv]
            case "inv1_on_inv2_failure":
                return [(c.inverter2, False)] if c.inverter2.exists else []
            case "inv2_on_inv1_failure":
                return [(c.inverter1, False)]
            case "inv1_manual" | "inv1_manual_inv2_on":
                return [(c.inverter1, True)]
            case "both_manual":
                return [(i, True) for i in all_inv]
            case "both_manual_tower1":
                return [(i, True) for i in t1_inv]
            case "inv2_manual" | "inv2_manual_inv1_on":
                return [(c.inverter2, True)] if c.inverter2.exists else []
            case "inv3_on_inv4_failure":
                return [(c.inverter4, False)] if c.inverter4.exists else []
            case "inv4_on_inv3_failure":
                return [(c.inverter3, False)] if c.inverter3.exists else []
            case "inv3_manual" | "inv3_manual_inv4_on":
                return [(c.inverter3, True)] if c.inverter3.exists else []
            case "both_manual_tower2":
                return [(i, True) for i in t2_inv]
            case "inv4_manual" | "inv4_manual_inv3_on":
                return [(c.inverter4, True)] if c.inverter4.exists else []
            case _:
                return []

    async def _apply_protection_state(self, system_state: str) -> None:
        """Apply side effects for protection-state transitions."""
        if system_state == "inv_on":
            return

        self.state.integral = 0.0
        self.state.last_error = 0.0
        self.state.last_target = 0.0
        self.state.last_grid_power = 0.0

        failure: HomeAssistantError | None = None
        for inverter, only_if_running in self._get_shutdown_targets(system_state):
            if not only_if_running or self._helper_state_for(inverter):
                try:
                    await self._async_shutdown_inverter(inverter)
                except HomeAssistantError as err:
                    failure = failure or err

        if failure is not None:
            raise failure

        self.state.boost_enabled = False

    async def _ensure_safe_outputs(self) -> None:
        """Ensure all inverter setpoints are at their safe fallback values."""
        if not self._is_manual(self.config.inverter1):
            await self._async_set_inverter_output(self.config.inverter1, 0.0)
        if self.config.inverter2.exists and not self._is_manual(self.config.inverter2):
            await self._async_set_inverter_output(self.config.inverter2, 0.0)
        if self.config.inverter3.exists and not self._is_manual(self.config.inverter3):
            await self._async_set_inverter_output(self.config.inverter3, 0.0)
        if self.config.inverter4.exists and not self._is_manual(self.config.inverter4):
            await self._async_set_inverter_output(self.config.inverter4, 0.0)

    async def _async_shutdown_inverter(self, inverter: InverterConfig) -> None:
        """Reset one inverter and switch it off."""
        failure: HomeAssistantError | None = None
        try:
            await self._async_set_inverter_output(inverter, 0.0)
        except HomeAssistantError as err:
            _LOGGER.exception("Unable to reset %s", inverter.control_entity)
            failure = err
        if inverter.switch_entity and self._is_on(inverter.switch_entity):
            try:
                await self.hass.services.async_call(
                    "switch",
                    "turn_off",
                    {"entity_id": inverter.switch_entity},
                    blocking=True,
                )
            except HomeAssistantError as err:
                _LOGGER.exception("Unable to turn off %s", inverter.switch_entity)
                failure = failure or err
        if failure is not None:
            raise failure
        self._set_helper_state_for(inverter, False)

    def _update_deadband_state(self) -> None:
        """Update deadband state and filtered error."""
        grid_sensor_p = self._get_float(self.config.power_sensor_entity)
        self.state.last_grid_power = round(grid_sensor_p, 1)
        offset = self.config.offset
        grid_p = grid_sensor_p - offset

        state = self.state.deadband_state
        db_min = self.config.deadband_min
        db_max = self.config.deadband_max

        if state == "neutral":
            if grid_p > db_max:
                new_state = "import"
            elif grid_p < db_min:
                new_state = "export"
            else:
                new_state = "neutral"
        elif state == "import":
            new_state = "neutral" if grid_p < db_max else "import"
        elif state == "export":
            new_state = "neutral" if grid_p > db_min else "export"
        else:
            new_state = "neutral"

        if state == "neutral" and new_state == "import":
            self.state.integral = 0.0

        self.state.deadband_state = new_state

        if grid_p > db_max:
            filtered_error = -(grid_p - db_max)
        elif grid_p < db_min:
            filtered_error = -(grid_p - db_min)
        else:
            filtered_error = 0.0

        self.state.deadband_filtered_error = round(filtered_error, 2)

    async def _async_apply_boost(self) -> None:
        """Apply boost output distribution."""
        inv1_on = self.state.inverter1_helper
        inv2_on = self.state.inverter2_helper if self.config.inverter2.exists else False
        inv3_on = self.state.inverter3_helper if self.config.inverter3.exists else False
        inv4_on = self.state.inverter4_helper if self.config.inverter4.exists else False
        p_sum = (
            (self.config.inverter1.rated_power if inv1_on else 0.0)
            + (self.config.inverter2.rated_power if inv2_on else 0.0)
            + (self._inverter_power_limit(self.config.inverter3) if inv3_on else 0.0)
            + (self.config.inverter4.rated_power if inv4_on else 0.0)
        )
        p_max_pow_inv = self.max_power_inverter_value
        boost_power = min(p_sum, p_max_pow_inv)
        if boost_power <= 0:
            if (
                inv3_on
                and self.config.inverter3.is_xt500
                and not self._is_manual(self.config.inverter3)
            ):
                await self._async_set_inverter_output(self.config.inverter3, 0.0)
            return  # No active inverters — nothing to boost

        p1, p2, p3, p4 = self._split_target(
            boost_power, inv1_on, inv2_on, inv3_on, inv4_on
        )
        if not self._is_manual(self.config.inverter1):
            await self._async_set_inverter_output(
                self.config.inverter1, p1, deye_threshold=DEYE_BOOST_HYSTERESIS
            )
        if self.config.inverter2.exists and not self._is_manual(self.config.inverter2):
            await self._async_set_inverter_output(
                self.config.inverter2, p2, deye_threshold=DEYE_BOOST_HYSTERESIS
            )
        if self.config.inverter3.exists and not self._is_manual(self.config.inverter3):
            await self._async_set_inverter_output(
                self.config.inverter3, p3, deye_threshold=DEYE_BOOST_HYSTERESIS
            )
        if self.config.inverter4.exists and not self._is_manual(self.config.inverter4):
            await self._async_set_inverter_output(
                self.config.inverter4, p4, deye_threshold=DEYE_BOOST_HYSTERESIS
            )

        if self._stopped or self._cycle_cancelled:
            return
        self.state.integral = 0.0
        self.state.last_error = 0.0
        self.state.deadband_filtered_error = 0.0
        self.state.last_target = boost_power

    async def _async_apply_pid(self) -> None:
        """Apply the PID control loop."""
        now_monotonic = time.monotonic()
        if self.state.last_run_monotonic == 0.0:
            dt = DEFAULT_DT_DEFAULT
        else:
            dt = now_monotonic - self.state.last_run_monotonic
            if dt > DEFAULT_DT_CLAMP_THRESHOLD:
                dt = DEFAULT_DT_DEFAULT
        self.state.last_run_monotonic = now_monotonic

        if now_monotonic < self.state.hold_until:
            return

        inv1_on = self.state.inverter1_helper
        inv2_on = self.state.inverter2_helper if self.config.inverter2.exists else False
        inv3_on = self.state.inverter3_helper if self.config.inverter3.exists else False
        inv4_on = self.state.inverter4_helper if self.config.inverter4.exists else False
        p_sum = (
            (self.config.inverter1.rated_power if inv1_on else 0.0)
            + (self.config.inverter2.rated_power if inv2_on else 0.0)
            + (self._inverter_power_limit(self.config.inverter3) if inv3_on else 0.0)
            + (self.config.inverter4.rated_power if inv4_on else 0.0)
        )
        p_max_pow_inv = self.max_power_inverter_value
        p_max_pow = min(p_sum, p_max_pow_inv)
        if p_max_pow <= 0:
            if (
                inv3_on
                and self.config.inverter3.is_xt500
                and not self._is_manual(self.config.inverter3)
            ):
                await self._async_set_inverter_output(self.config.inverter3, 0.0)
            return  # No active inverters — do not update state
        p_min_pow = min(self._calculate_min_power(), p_max_pow)

        inv1_current = self._current_inverter_power(self.config.inverter1, inv1_on)
        inv2_current = self._current_inverter_power(self.config.inverter2, inv2_on)
        inv3_current = self._current_inverter_power(self.config.inverter3, inv3_on)
        inv4_current = self._current_inverter_power(self.config.inverter4, inv4_on)
        total_curr = inv1_current + inv2_current + inv3_current + inv4_current
        error = self.state.deadband_filtered_error

        kp_err_factor = min(
            1.0, (abs(error) / max(self.config.kp_error_scale, 1.0)) ** 0.7
        )
        kp_eff = (
            self.config.kp_min
            + (self.config.kp_max - self.config.kp_min) * kp_err_factor
        )
        kaw = self.config.ki / kp_eff if kp_eff > 0 else 0.0
        integ_limit = p_max_pow * DEFAULT_INTEGRAL_LIMIT_PCT

        u_raw = kp_eff * error + self.state.integral
        u_sat = 0.0 if u_raw < 0 else min(u_raw, p_max_pow)
        raw_new_integral = (
            self.state.integral
            + self.config.ki * error * dt
            + kaw * (u_sat - u_raw) * dt
        )
        new_integral = max(-integ_limit, min(raw_new_integral, integ_limit))

        kd_err_factor = min(1.0, abs(error) / max(self.config.kd_error_scale, 1.0))
        kd_dt_factor = self.config.kd_dt_ref / dt if dt > 0 else 0.0
        kd_eff = self.config.kd * kd_err_factor * kd_dt_factor
        raw_derivative = (
            kd_eff * ((error - self.state.last_error) / dt) if dt > 0 else 0.0
        )
        derivative = max(-self.config.kd_max, min(raw_derivative, self.config.kd_max))

        p_offset = kp_eff * error + new_integral + derivative
        raw_target_p = total_curr - p_offset
        diff = raw_target_p - self.state.last_target
        delta_up = max(500.0, diff * 0.7) if diff > 0 else 0.0
        delta_down = max(200.0, (-diff) * 0.4) if diff < 0 else 0.0
        target_p_raw = self.state.last_target + sorted([-delta_down, diff, delta_up])[1]
        target_p = max(p_min_pow, min(target_p_raw, p_max_pow))

        p1, p2, p3, p4 = self._split_target(
            target_p, inv1_on, inv2_on, inv3_on, inv4_on
        )
        prev_inv1 = (
            self._get_float(self.config.inverter1.control_entity)
            if inv1_on and self.config.inverter1.control_entity
            else 0.0
        )
        prev_inv2 = (
            self._get_float(self.config.inverter2.control_entity)
            if inv2_on and self.config.inverter2.control_entity
            else 0.0
        )
        prev_inv3 = (
            self._get_float(self.config.inverter3.control_entity)
            if inv3_on and self.config.inverter3.control_entity
            else 0.0
        )
        prev_inv4 = (
            self._get_float(self.config.inverter4.control_entity)
            if inv4_on and self.config.inverter4.control_entity
            else 0.0
        )
        if not self._is_manual(self.config.inverter1):
            await self._async_set_inverter_output(
                self.config.inverter1, p1, deye_threshold=DEYE_PID_HYSTERESIS
            )
        if self.config.inverter2.exists and not self._is_manual(self.config.inverter2):
            await self._async_set_inverter_output(
                self.config.inverter2, p2, deye_threshold=DEYE_PID_HYSTERESIS
            )
        if self.config.inverter3.exists and not self._is_manual(self.config.inverter3):
            await self._async_set_inverter_output(
                self.config.inverter3, p3, deye_threshold=DEYE_PID_HYSTERESIS
            )
        if self.config.inverter4.exists and not self._is_manual(self.config.inverter4):
            await self._async_set_inverter_output(
                self.config.inverter4, p4, deye_threshold=DEYE_PID_HYSTERESIS
            )

        if self._stopped or self._cycle_cancelled:
            return
        val_inv1 = self._target_control_value(self.config.inverter1, p1, inv1_on)
        val_inv2 = self._target_control_value(self.config.inverter2, p2, inv2_on)
        val_inv3 = self._target_control_value(self.config.inverter3, p3, inv3_on)
        val_inv4 = self._target_control_value(self.config.inverter4, p4, inv4_on)
        if (
            self._entering_run_mode(self.config.inverter1, prev_inv1, val_inv1, inv1_on)
            or self._entering_run_mode(
                self.config.inverter2, prev_inv2, val_inv2, inv2_on
            )
            or self._entering_run_mode(
                self.config.inverter3, prev_inv3, val_inv3, inv3_on
            )
            or self._entering_run_mode(
                self.config.inverter4, prev_inv4, val_inv4, inv4_on
            )
        ):
            self.state.hold_until = now_monotonic + self.config.hold_time
            self.state.integral = 0.0
            self.state.last_error = 0.0
            return

        self.state.integral = round(new_integral, 2)
        self.state.last_error = round(error, 2)
        self.state.last_target = round(target_p, 2)

    def _calculate_min_power(self) -> float:
        """Calculate the minimum controller power."""
        min_power = self.min_power_inverter_value
        active_apsystems = sum(
            inverter.is_apsystems
            for inverter in (
                self.config.inverter1,
                self.config.inverter2,
                self.config.inverter3,
                self.config.inverter4,
            )
            if inverter.exists and self._helper_state_for(inverter)
        )
        if active_apsystems >= 2:
            return max(min_power, MIN_APSYSTEMS_POWER_DUAL)
        if active_apsystems == 1:
            return max(min_power, MIN_APSYSTEMS_POWER_SINGLE)
        return max(min_power, 0.0)

    def _current_inverter_power(self, inverter: InverterConfig, is_on: bool) -> float:
        """Return the current inverter output in watts."""
        if not inverter.exists or not is_on or not inverter.control_entity:
            return 0.0
        if inverter.is_deye:
            return (
                self._get_float(inverter.control_entity)
                / 100.0
                * inverter.rated_power
                / (1 - self.config.deye_correction_factor / 100.0)
            )
        if inverter.power_sensor_entity:
            return self._get_float(
                inverter.power_sensor_entity, self._get_float(inverter.control_entity)
            )
        return self._get_float(inverter.control_entity)

    def _inverter_power_limit(self, inverter: InverterConfig) -> float:
        """Return the maximum controllable output of an inverter."""
        if inverter.is_xt500:
            return min(
                int(inverter.rated_power),
                max(
                    0,
                    int(
                        self._get_float(
                            self.config.xt500_max_inverter_power_setpoint_entity
                        )
                    ),
                ),
            )
        return inverter.rated_power

    def _split_target(
        self,
        target_power: float,
        inv1_on: bool,
        inv2_on: bool,
        inv3_on: bool = False,
        inv4_on: bool = False,
    ) -> tuple[float, float, float, float]:
        """Split target power proportionally between all active inverters."""
        total = (
            (self.config.inverter1.rated_power if inv1_on else 0.0)
            + (self.config.inverter2.rated_power if inv2_on else 0.0)
            + (self.config.inverter3.rated_power if inv3_on else 0.0)
            + (self.config.inverter4.rated_power if inv4_on else 0.0)
        )
        if total <= 0.0:
            return 0.0, 0.0, 0.0, 0.0
        if inv3_on and self.config.inverter3.is_xt500:
            xt500_limit = self._inverter_power_limit(self.config.inverter3)
            xt500_share = target_power * self.config.inverter3.rated_power / total
            if xt500_share > xt500_limit:
                other_total = total - self.config.inverter3.rated_power
                if other_total <= 0:
                    return 0.0, 0.0, xt500_limit, 0.0
                other_target = min(target_power - xt500_limit, other_total)
                return (
                    round(
                        other_target * self.config.inverter1.rated_power / other_total,
                        1,
                    )
                    if inv1_on
                    else 0.0,
                    round(
                        other_target * self.config.inverter2.rated_power / other_total,
                        1,
                    )
                    if inv2_on
                    else 0.0,
                    xt500_limit,
                    round(
                        other_target * self.config.inverter4.rated_power / other_total,
                        1,
                    )
                    if inv4_on
                    else 0.0,
                )
        p1 = (
            round(target_power * self.config.inverter1.rated_power / total, 1)
            if inv1_on
            else 0.0
        )
        p2 = (
            round(target_power * self.config.inverter2.rated_power / total, 1)
            if inv2_on
            else 0.0
        )
        p3 = (
            round(target_power * self.config.inverter3.rated_power / total, 1)
            if inv3_on
            else 0.0
        )
        p4 = (
            round(target_power * self.config.inverter4.rated_power / total, 1)
            if inv4_on
            else 0.0
        )
        return p1, p2, p3, p4

    async def _async_set_inverter_output(
        self,
        inverter: InverterConfig,
        target_power: float,
        *,
        deye_threshold: float = DEYE_BOOST_HYSTERESIS,
    ) -> None:
        """Write one inverter control value."""
        if self._control_cycle_cancelled():
            return
        if not inverter.exists or not inverter.control_entity:
            return
        if self._inverter_tower_unavailable(inverter):
            return
        if inverter.is_xt500 and self.state.system_state_xt500 == "charge":
            return

        value = self._target_control_value(
            inverter, target_power, self._helper_state_for(inverter)
        )
        current = self._get_float(inverter.control_entity)
        if inverter.is_deye:
            threshold = deye_threshold
        elif inverter.is_xt500:
            threshold = XT500_HYSTERESIS
        else:
            threshold = APSYSTEMS_HYSTERESIS
        if math.fabs(value - current) <= threshold:
            return

        await self.hass.services.async_call(
            "number",
            "set_value",
            {"entity_id": inverter.control_entity, "value": value},
            blocking=True,
        )
        if self._control_cycle_cancelled():
            safe_value = MIN_APSYSTEMS_POWER_SINGLE if inverter.is_apsystems else 0
            if value != safe_value:
                await self.hass.services.async_call(
                    "number",
                    "set_value",
                    {"entity_id": inverter.control_entity, "value": safe_value},
                    blocking=True,
                )

    def _target_control_value(
        self, inverter: InverterConfig, target_power: float, is_on: bool
    ) -> float:
        """Translate target power to the inverter control value."""
        if inverter.is_xt500:
            if not inverter.exists or not is_on:
                return 0.0
            return min(max(0, int(target_power)), self._inverter_power_limit(inverter))
        if not inverter.exists or not is_on:
            return 0.0 if inverter.is_deye else MIN_APSYSTEMS_POWER_SINGLE
        if inverter.is_deye:
            if inverter.rated_power <= 0:
                return 0.0
            return min(
                round(
                    target_power
                    / inverter.rated_power
                    * (100 - self.config.deye_correction_factor),
                    1,
                ),
                100.0,
            )
        if inverter.rated_power >= MIN_APSYSTEMS_POWER_SINGLE:
            return max(
                min(int(target_power), int(inverter.rated_power)),
                MIN_APSYSTEMS_POWER_SINGLE,
            )
        return MIN_APSYSTEMS_POWER_SINGLE

    def _entering_run_mode(
        self,
        inverter: InverterConfig,
        previous_value: float,
        new_value: float,
        is_on: bool,
    ) -> bool:
        """Return whether an inverter has just been ramped from idle to active."""
        if not inverter.exists or not is_on:
            return False
        if inverter.is_xt500:
            return previous_value <= 0 < new_value
        if inverter.is_deye:
            return previous_value == 0 and new_value != 0
        return previous_value <= MIN_APSYSTEMS_POWER_SINGLE < new_value

    def _get_float(self, entity_id: str | None, default: float = 0.0) -> float:
        """Read a float state with a fallback."""
        if not entity_id:
            return default
        state = self.hass.states.get(entity_id)
        if state is None:
            return default
        try:
            return float(state.state)
        except TypeError, ValueError:
            return default

    def _is_on(self, entity_id: str | None) -> bool:
        """Return whether an entity is currently on."""
        if not entity_id:
            return False
        state = self.hass.states.get(entity_id)
        return state is not None and state.state == STATE_ON

    def _is_state_available(self, entity_id: str | None) -> bool:
        """Return whether an entity has an actionable state."""
        if not entity_id:
            return False
        state = self.hass.states.get(entity_id)
        return state is not None and state.state not in {
            "",
            STATE_UNKNOWN,
            STATE_UNAVAILABLE,
        }
