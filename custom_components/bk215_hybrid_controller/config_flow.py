"""Config flow for the BK215 hybrid controller integration."""

import logging
from typing import Any

import probatio

from homeassistant import config_entries
from homeassistant.config_entries import ConfigFlowResult
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    EntitySelector,
    EntitySelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .const import (
    DEFAULT_BUFFER_SOC,
    DEFAULT_BYPASS_HYSTERESIS,
    DEFAULT_CHARGE_LIMIT_START,
    DEFAULT_DEADBAND_MAX,
    DEFAULT_DEADBAND_MIN,
    DEFAULT_HOLD_TIME,
    DEFAULT_INTERVAL_SECONDS,
    DEFAULT_KD,
    DEFAULT_KD_2T,
    DEFAULT_KD_DT_REF,
    DEFAULT_KD_DT_REF_2T,
    DEFAULT_KD_ERROR_SCALE,
    DEFAULT_KD_MAX,
    DEFAULT_KI,
    DEFAULT_KI_2T,
    DEFAULT_KP_ERROR_SCALE,
    DEFAULT_KP_MAX,
    DEFAULT_KP_MAX_2T,
    DEFAULT_KP_MIN,
    DEFAULT_MAX_POWER_INVERTER,
    DEFAULT_MAX_POWER_INVERTER_LIMIT,
    DEFAULT_MIN_POWER_INVERTER,
    DEFAULT_MIN_POWER_INVERTER_LIMIT,
    DEFAULT_NAME,
    DOMAIN,
    XT500_RATED_POWER,
)
from .models import InverterConfig

_LOGGER = logging.getLogger(__name__)


def _entity(domain: str) -> EntitySelector:
    return EntitySelector(EntitySelectorConfig(domain=domain))


INVERTER_TYPE_SELECTOR = SelectSelector(
    SelectSelectorConfig(
        options=["Deye", "APsystems"],
        mode=SelectSelectorMode.DROPDOWN,
    )
)

EV3600_SELECTOR = SelectSelector(
    SelectSelectorConfig(
        options=["no", "yes"],
        mode=SelectSelectorMode.DROPDOWN,
        translation_key="yes_no",
    )
)

TOWER2_STORAGE_TYPE_SELECTOR = SelectSelector(
    SelectSelectorConfig(
        options=["none", "bk215", "xt500"],
        mode=SelectSelectorMode.DROPDOWN,
        translation_key="tower2_storage_type",
    )
)


class ConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle the config flow."""

    VERSION = 1
    MINOR_VERSION = 1

    def __init__(self) -> None:
        """Initialize the config flow."""
        self._data: dict[str, Any] = {}

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> BK215HybridControllerOptionsFlow:
        """Return the options flow handler."""
        return BK215HybridControllerOptionsFlow(config_entry)

    @staticmethod
    def _merge_general_defaults(data: dict[str, Any]) -> dict[str, Any]:
        """Merge defaults for optional general settings."""
        return {
            "charge_limit_start": DEFAULT_CHARGE_LIMIT_START,
            "interval_seconds": DEFAULT_INTERVAL_SECONDS,
            "max_power_inverter": DEFAULT_MAX_POWER_INVERTER,
            "max_power_inverter_limit": DEFAULT_MAX_POWER_INVERTER_LIMIT,
            "min_power_inverter": DEFAULT_MIN_POWER_INVERTER,
            "min_power_inverter_limit": DEFAULT_MIN_POWER_INVERTER_LIMIT,
            "deadband_min": DEFAULT_DEADBAND_MIN,
            "deadband_max": DEFAULT_DEADBAND_MAX,
            "buffer_soc": DEFAULT_BUFFER_SOC,
            "bypass_hysteresis": DEFAULT_BYPASS_HYSTERESIS,
            "hold_time": DEFAULT_HOLD_TIME,
            **data,
        }

    @staticmethod
    def _merge_pid_defaults(data: dict[str, Any]) -> dict[str, Any]:
        """Merge defaults for optional PID settings."""
        return {
            "kp_min": DEFAULT_KP_MIN,
            "kp_max": DEFAULT_KP_MAX,
            "kp_error_scale": DEFAULT_KP_ERROR_SCALE,
            "ki": DEFAULT_KI,
            "kd": DEFAULT_KD,
            "kd_error_scale": DEFAULT_KD_ERROR_SCALE,
            "kd_dt_ref": DEFAULT_KD_DT_REF,
            "kd_max": DEFAULT_KD_MAX,
            **data,
        }

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Collect general plant settings."""
        if user_input is not None:
            self._data.update(self._merge_general_defaults(user_input))
            if user_input.get("ev3600_tower1") == "yes":
                return await self.async_step_ev3600_tower1()
            self._data["ev3600_charge_mode_tower1"] = ""
            self._data["ev3600_charge_power_tower1"] = ""
            return await self.async_step_inverter1()

        schema = probatio.Schema(
            {
                probatio.Optional("name", default=DEFAULT_NAME): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.TEXT)
                ),
                probatio.Required("avg_battery_soc"): _entity("sensor"),
                probatio.Required("discharge_limit_a"): _entity("number"),
                probatio.Required("discharge_limit_b"): _entity("sensor"),
                probatio.Optional("input_power_entity_tower1"): _entity("sensor"),
                probatio.Required("ev3600_tower1", default="no"): EV3600_SELECTOR,
                probatio.Required("power_sensor_entity"): _entity("sensor"),
                probatio.Optional(
                    "interval_seconds", default=DEFAULT_INTERVAL_SECONDS
                ): NumberSelector(
                    NumberSelectorConfig(min=1, max=30, step=1, unit_of_measurement="s")
                ),
                probatio.Optional(
                    "deadband_min", default=DEFAULT_DEADBAND_MIN
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=-150, max=0, step=1, unit_of_measurement="W"
                    )
                ),
                probatio.Optional(
                    "deadband_max", default=DEFAULT_DEADBAND_MAX
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=0, max=100, step=1, unit_of_measurement="W"
                    )
                ),
                probatio.Optional(
                    "buffer_soc", default=DEFAULT_BUFFER_SOC
                ): NumberSelector(
                    NumberSelectorConfig(min=0, max=10, step=1, unit_of_measurement="%")
                ),
                probatio.Optional(
                    "max_power_inverter_limit",
                    default=DEFAULT_MAX_POWER_INVERTER_LIMIT,
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=100,
                        max=5000,
                        step=10,
                        unit_of_measurement="W",
                    )
                ),
                probatio.Optional(
                    "min_power_inverter_limit",
                    default=DEFAULT_MIN_POWER_INVERTER_LIMIT,
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=0,
                        max=2500,
                        step=10,
                        unit_of_measurement="W",
                    )
                ),
                probatio.Optional(
                    "hold_time", default=DEFAULT_HOLD_TIME
                ): NumberSelector(
                    NumberSelectorConfig(min=5, max=60, step=1, unit_of_measurement="s")
                ),
                probatio.Optional(
                    "bypass_hysteresis", default=DEFAULT_BYPASS_HYSTERESIS
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=1,
                        max=20,
                        step=1,
                        unit_of_measurement="%",
                    )
                ),
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema)

    async def async_step_ev3600_tower1(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Collect EV3600 entities for tower 1."""
        if user_input is not None:
            self._data.update(user_input)
            return await self.async_step_inverter1()

        schema = probatio.Schema(
            {
                probatio.Required("ev3600_charge_mode_tower1"): _entity("switch"),
                probatio.Required("ev3600_charge_power_tower1"): _entity("sensor"),
            }
        )
        return self.async_show_form(step_id="ev3600_tower1", data_schema=schema)

    async def async_step_inverter1(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Collect inverter 1 settings."""
        if user_input is not None:
            self._data["inverter1"] = user_input
            return await self.async_step_inverter2()

        schema = probatio.Schema(
            {
                probatio.Required(
                    "inverter_type", default="Deye"
                ): INVERTER_TYPE_SELECTOR,
                probatio.Required("control_entity"): _entity("number"),
                probatio.Required("rated_power"): NumberSelector(
                    NumberSelectorConfig(
                        min=300, max=2500, step=100, unit_of_measurement="W"
                    )
                ),
                probatio.Required("switch_entity"): _entity("switch"),
                probatio.Optional("power_sensor_entity"): _entity("sensor"),
            }
        )
        return self.async_show_form(step_id="inverter1", data_schema=schema)

    async def async_step_inverter2(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Collect optional inverter 2 settings."""
        if user_input is not None:
            self._data["inverter2"] = {
                "inverter_type": "Deye",
                "rated_power": 0,
                **user_input,
            }
            return await self.async_step_tower2()

        schema = probatio.Schema(
            {
                probatio.Optional(
                    "inverter_type", default="Deye"
                ): INVERTER_TYPE_SELECTOR,
                probatio.Optional("control_entity"): _entity("number"),
                probatio.Optional("rated_power", default=0): NumberSelector(
                    NumberSelectorConfig(
                        min=0, max=2500, step=100, unit_of_measurement="W"
                    )
                ),
                probatio.Optional("switch_entity"): _entity("switch"),
                probatio.Optional("power_sensor_entity"): _entity("sensor"),
            }
        )
        return self.async_show_form(step_id="inverter2", data_schema=schema)

    async def async_step_tower2(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage second tower options."""
        if user_input is not None:
            storage_type = user_input["tower2_storage_type"]
            self._data["tower2_storage_type"] = storage_type
            if storage_type == "none":
                self._data.update(
                    {
                        "tower2_enabled": False,
                        "avg_battery_soc_2": "",
                        "discharge_limit_a_2": "",
                        "discharge_limit_b_2": "",
                        "input_power_entity_tower2": "",
                        "ev3600_tower2": "no",
                        "ev3600_charge_mode_tower2": "",
                        "ev3600_charge_power_tower2": "",
                        "inverter3": InverterConfig.from_dict({}).as_dict(),
                        "inverter4": InverterConfig.from_dict({}).as_dict(),
                    }
                )
                return await self.async_step_pid()
            if storage_type == "xt500":
                return await self.async_step_tower2_xt500()
            return await self.async_step_tower2_bk215()

        schema = probatio.Schema(
            {
                probatio.Required(
                    "tower2_storage_type", default="none"
                ): TOWER2_STORAGE_TYPE_SELECTOR,
            }
        )
        return self.async_show_form(step_id="tower2", data_schema=schema)

    async def async_step_tower2_bk215(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Collect optional BK215 second tower settings."""
        schema = probatio.Schema(
            {
                probatio.Required("avg_battery_soc_2"): _entity("sensor"),
                probatio.Required("discharge_limit_a_2"): _entity("number"),
                probatio.Required("discharge_limit_b_2"): _entity("sensor"),
                probatio.Optional("input_power_entity_tower2"): _entity("sensor"),
                probatio.Required("ev3600_tower2", default="no"): EV3600_SELECTOR,
            }
        )

        if user_input is not None:
            self._data.update(user_input)
            self._data["tower2_storage_type"] = "bk215"
            self._data["tower2_enabled"] = True
            if user_input.get("ev3600_tower2") == "yes":
                return await self.async_step_ev3600_tower2()
            self._data["ev3600_charge_mode_tower2"] = ""
            self._data["ev3600_charge_power_tower2"] = ""
            return await self.async_step_inverter3()

        return self.async_show_form(step_id="tower2_bk215", data_schema=schema)

    async def async_step_tower2_xt500(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Collect XT500 second tower settings."""
        if user_input is not None:
            self._data.update(user_input)
            self._data.update(
                {
                    "tower2_enabled": True,
                    "tower2_storage_type": "xt500",
                    "avg_battery_soc_2": user_input["xt500_soc_entity"],
                    "discharge_limit_a_2": user_input["xt500_discharge_limit_entity"],
                    "discharge_limit_b_2": user_input["xt500_discharge_limit_entity"],
                    "input_power_entity_tower2": user_input[
                        "xt500_pv_input_power_entity"
                    ],
                    "ev3600_tower2": "no",
                    "ev3600_charge_mode_tower2": "",
                    "ev3600_charge_power_tower2": "",
                }
            )
            return await self.async_step_pid()

        schema = probatio.Schema(
            {
                probatio.Required("xt500_soc_entity"): _entity("sensor"),
                probatio.Required("xt500_discharge_limit_entity"): _entity("number"),
                probatio.Required("xt500_pv_input_power_entity"): _entity("sensor"),
                probatio.Required("xt500_system_power_load_entity"): _entity("sensor"),
                probatio.Required("xt500_system_power_grid_entity"): _entity("sensor"),
                probatio.Required("xt500_grid_power_setpoint_entity"): _entity(
                    "number"
                ),
                probatio.Required("xt500_max_inverter_power_setpoint_entity"): _entity(
                    "number"
                ),
                probatio.Required(
                    "xt500_rated_power", default=XT500_RATED_POWER
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=100, max=2400, step=100, unit_of_measurement="W"
                    )
                ),
            }
        )
        return self.async_show_form(step_id="tower2_xt500", data_schema=schema)

    async def async_step_ev3600_tower2(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Collect EV3600 entities for tower 2."""
        if user_input is not None:
            self._data.update(user_input)
            return await self.async_step_inverter3()

        schema = probatio.Schema(
            {
                probatio.Required("ev3600_charge_mode_tower2"): _entity("switch"),
                probatio.Required("ev3600_charge_power_tower2"): _entity("sensor"),
            }
        )
        return self.async_show_form(step_id="ev3600_tower2", data_schema=schema)

    async def async_step_inverter3(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Collect inverter 3 settings (mandatory for tower 2)."""
        if user_input is not None:
            self._data["inverter3"] = user_input
            return await self.async_step_inverter4()

        schema = probatio.Schema(
            {
                probatio.Required(
                    "inverter_type", default="Deye"
                ): INVERTER_TYPE_SELECTOR,
                probatio.Required("control_entity"): _entity("number"),
                probatio.Required("rated_power"): NumberSelector(
                    NumberSelectorConfig(
                        min=300, max=2500, step=100, unit_of_measurement="W"
                    )
                ),
                probatio.Required("switch_entity"): _entity("switch"),
                probatio.Optional("power_sensor_entity"): _entity("sensor"),
            }
        )
        return self.async_show_form(step_id="inverter3", data_schema=schema)

    async def async_step_inverter4(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Collect optional inverter 4 settings."""
        if user_input is not None:
            self._data["inverter4"] = {
                "inverter_type": "Deye",
                "rated_power": 0,
                **user_input,
            }
            return await self.async_step_pid()

        schema = probatio.Schema(
            {
                probatio.Optional(
                    "inverter_type", default="Deye"
                ): INVERTER_TYPE_SELECTOR,
                probatio.Optional("control_entity"): _entity("number"),
                probatio.Optional("rated_power", default=0): NumberSelector(
                    NumberSelectorConfig(
                        min=0, max=2500, step=100, unit_of_measurement="W"
                    )
                ),
                probatio.Optional("switch_entity"): _entity("switch"),
                probatio.Optional("power_sensor_entity"): _entity("sensor"),
            }
        )
        return self.async_show_form(step_id="inverter4", data_schema=schema)

    async def async_step_pid(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Collect PID settings and finish the flow."""
        if user_input is not None:
            self._data.update(self._merge_pid_defaults(user_input))

            try:
                data = {
                    "avg_battery_soc": self._data["avg_battery_soc"],
                    "charge_limit_start": float(self._data["charge_limit_start"]),
                    "discharge_limit_a": self._data["discharge_limit_a"],
                    "discharge_limit_b": self._data["discharge_limit_b"],
                    "input_power_entity_tower1": self._data.get(
                        "input_power_entity_tower1", ""
                    )
                    or "",
                    "power_sensor_entity": self._data["power_sensor_entity"],
                    "max_power_inverter": min(
                        float(self._data["max_power_inverter"]),
                        float(self._data["max_power_inverter_limit"]),
                    ),
                    "max_power_inverter_limit": float(
                        self._data["max_power_inverter_limit"]
                    ),
                    "min_power_inverter": min(
                        float(self._data["min_power_inverter"]),
                        float(self._data["min_power_inverter_limit"]),
                    ),
                    "min_power_inverter_limit": float(
                        self._data["min_power_inverter_limit"]
                    ),
                    "interval_seconds": int(self._data["interval_seconds"]),
                    "deadband_min": float(self._data["deadband_min"]),
                    "deadband_max": float(self._data["deadband_max"]),
                    "buffer_soc": float(self._data["buffer_soc"]),
                    "hold_time": int(self._data["hold_time"]),
                    "bypass_hysteresis": float(self._data["bypass_hysteresis"]),
                    "kp_min": float(self._data["kp_min"]),
                    "kp_max": float(self._data["kp_max"]),
                    "kp_error_scale": float(self._data["kp_error_scale"]),
                    "ki": float(self._data["ki"]),
                    "kd": float(self._data["kd"]),
                    "kd_error_scale": float(self._data["kd_error_scale"]),
                    "kd_dt_ref": float(self._data["kd_dt_ref"]),
                    "kd_max": float(self._data["kd_max"]),
                    "inverter1": InverterConfig.from_dict(
                        self._data["inverter1"]
                    ).as_dict(),
                    "inverter2": InverterConfig.from_dict(
                        self._data.get("inverter2", {})
                    ).as_dict(),
                    "ev3600_tower1_enabled": self._data.get("ev3600_tower1") == "yes",
                    "ev3600_charge_mode_tower1": self._data.get(
                        "ev3600_charge_mode_tower1", ""
                    ),
                    "ev3600_charge_power_tower1": self._data.get(
                        "ev3600_charge_power_tower1", ""
                    ),
                    "tower2_enabled": bool(self._data.get("tower2_enabled", False)),
                    "avg_battery_soc_2": self._data.get("avg_battery_soc_2", ""),
                    "discharge_limit_a_2": self._data.get("discharge_limit_a_2", ""),
                    "discharge_limit_b_2": self._data.get("discharge_limit_b_2", ""),
                    "tower2_storage_type": self._data.get(
                        "tower2_storage_type", "bk215"
                    ),
                    "xt500_soc_entity": self._data.get("xt500_soc_entity", ""),
                    "xt500_discharge_limit_entity": self._data.get(
                        "xt500_discharge_limit_entity", ""
                    ),
                    "xt500_pv_input_power_entity": self._data.get(
                        "xt500_pv_input_power_entity", ""
                    ),
                    "xt500_system_power_load_entity": self._data.get(
                        "xt500_system_power_load_entity", ""
                    ),
                    "xt500_system_power_grid_entity": self._data.get(
                        "xt500_system_power_grid_entity", ""
                    ),
                    "xt500_grid_power_setpoint_entity": self._data.get(
                        "xt500_grid_power_setpoint_entity", ""
                    ),
                    "xt500_rated_power": float(
                        self._data.get("xt500_rated_power", XT500_RATED_POWER)
                    ),
                    "xt500_max_inverter_power_setpoint_entity": self._data.get(
                        "xt500_max_inverter_power_setpoint_entity", ""
                    ),
                    "input_power_entity_tower2": self._data.get(
                        "input_power_entity_tower2", ""
                    )
                    or "",
                    "ev3600_tower2_enabled": self._data.get("ev3600_tower2") == "yes",
                    "ev3600_charge_mode_tower2": self._data.get(
                        "ev3600_charge_mode_tower2", ""
                    ),
                    "ev3600_charge_power_tower2": self._data.get(
                        "ev3600_charge_power_tower2", ""
                    ),
                    "inverter3": InverterConfig.from_dict(
                        self._data.get("inverter3", {})
                    ).as_dict(),
                    "inverter4": InverterConfig.from_dict(
                        self._data.get("inverter4", {})
                    ).as_dict(),
                }

                return self.async_create_entry(
                    title=self._data.get("name", DEFAULT_NAME), data=data
                )
            except KeyError, TypeError, ValueError:
                _LOGGER.exception("Failed to create config entry from config flow data")
                return self.async_show_form(
                    step_id="pid",
                    data_schema=probatio.Schema(
                        {
                            probatio.Optional(
                                "kp_min", default=self._data["kp_min"]
                            ): NumberSelector(
                                NumberSelectorConfig(min=0.01, max=2.0, step=0.01)
                            ),
                            probatio.Optional(
                                "kp_max", default=self._data["kp_max"]
                            ): NumberSelector(
                                NumberSelectorConfig(min=0.05, max=3.0, step=0.01)
                            ),
                            probatio.Optional(
                                "kp_error_scale", default=self._data["kp_error_scale"]
                            ): NumberSelector(
                                NumberSelectorConfig(min=50, max=3000, step=10)
                            ),
                            probatio.Optional(
                                "ki", default=self._data["ki"]
                            ): NumberSelector(
                                NumberSelectorConfig(min=0.001, max=1.0, step=0.001)
                            ),
                            probatio.Optional(
                                "kd", default=self._data["kd"]
                            ): NumberSelector(
                                NumberSelectorConfig(min=0.0, max=2.0, step=0.01)
                            ),
                            probatio.Optional(
                                "kd_error_scale", default=self._data["kd_error_scale"]
                            ): NumberSelector(
                                NumberSelectorConfig(min=0, max=3000, step=10)
                            ),
                            probatio.Optional(
                                "kd_dt_ref", default=self._data["kd_dt_ref"]
                            ): NumberSelector(
                                NumberSelectorConfig(min=0.1, max=10.0, step=0.1)
                            ),
                            probatio.Optional(
                                "kd_max", default=self._data["kd_max"]
                            ): NumberSelector(
                                NumberSelectorConfig(min=0.0, max=100.0, step=0.01)
                            ),
                        }
                    ),
                    errors={"base": "unknown"},
                )

        schema = probatio.Schema(
            {
                probatio.Optional("kp_min", default=DEFAULT_KP_MIN): NumberSelector(
                    NumberSelectorConfig(min=0.01, max=2.0, step=0.01)
                ),
                probatio.Optional(
                    "kp_max",
                    default=DEFAULT_KP_MAX_2T
                    if self._data.get("tower2_enabled")
                    else DEFAULT_KP_MAX,
                ): NumberSelector(NumberSelectorConfig(min=0.05, max=3.0, step=0.01)),
                probatio.Optional(
                    "kp_error_scale", default=DEFAULT_KP_ERROR_SCALE
                ): NumberSelector(NumberSelectorConfig(min=50, max=3000, step=10)),
                probatio.Optional(
                    "ki",
                    default=DEFAULT_KI_2T
                    if self._data.get("tower2_enabled")
                    else DEFAULT_KI,
                ): NumberSelector(NumberSelectorConfig(min=0.001, max=1.0, step=0.001)),
                probatio.Optional(
                    "kd",
                    default=DEFAULT_KD_2T
                    if self._data.get("tower2_enabled")
                    else DEFAULT_KD,
                ): NumberSelector(NumberSelectorConfig(min=0.0, max=2.0, step=0.01)),
                probatio.Optional(
                    "kd_error_scale", default=DEFAULT_KD_ERROR_SCALE
                ): NumberSelector(NumberSelectorConfig(min=0, max=3000, step=10)),
                probatio.Optional(
                    "kd_dt_ref",
                    default=DEFAULT_KD_DT_REF_2T
                    if self._data.get("tower2_enabled")
                    else DEFAULT_KD_DT_REF,
                ): NumberSelector(NumberSelectorConfig(min=0.1, max=10.0, step=0.1)),
                probatio.Optional("kd_max", default=DEFAULT_KD_MAX): NumberSelector(
                    NumberSelectorConfig(min=0.0, max=100.0, step=0.01)
                ),
            }
        )
        return self.async_show_form(step_id="pid", data_schema=schema)


class BK215HybridControllerOptionsFlow(config_entries.OptionsFlowWithReload):
    """Handle options for the BK215 hybrid controller integration."""

    def __init__(self, config_entry: config_entries.ConfigEntry) -> None:
        """Initialize options flow."""
        self._entry = config_entry
        self._options: dict[str, Any] = {}
        self._config: dict[str, Any] = {
            **dict(config_entry.data),
            **dict(config_entry.options),
        }

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage general options."""
        if user_input is not None:
            self._options.update(user_input)
            self._options["input_power_entity_tower1"] = (
                user_input.get("input_power_entity_tower1") or ""
            )
            self._options["ev3600_tower1_enabled"] = (
                self._options.pop("ev3600_tower1", "no") == "yes"
            )
            if self._options["ev3600_tower1_enabled"]:
                return await self.async_step_ev3600_tower1()
            self._options["ev3600_charge_mode_tower1"] = ""
            self._options["ev3600_charge_power_tower1"] = ""
            return await self.async_step_inverter1()

        schema = self.add_suggested_values_to_schema(
            probatio.Schema(
                {
                    probatio.Required(
                        "avg_battery_soc",
                        default=self._config["avg_battery_soc"],
                    ): _entity("sensor"),
                    probatio.Required(
                        "discharge_limit_a",
                        default=self._config["discharge_limit_a"],
                    ): _entity("number"),
                    probatio.Required(
                        "discharge_limit_b",
                        default=self._config["discharge_limit_b"],
                    ): _entity("sensor"),
                    probatio.Optional("input_power_entity_tower1"): _entity("sensor"),
                    probatio.Required(
                        "ev3600_tower1",
                        default="yes"
                        if self._config.get("ev3600_tower1_enabled")
                        else "no",
                    ): EV3600_SELECTOR,
                    probatio.Required(
                        "power_sensor_entity",
                        default=self._config["power_sensor_entity"],
                    ): _entity("sensor"),
                    probatio.Optional(
                        "interval_seconds",
                        default=int(
                            self._config.get(
                                "interval_seconds", DEFAULT_INTERVAL_SECONDS
                            )
                        ),
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=1, max=30, step=1, unit_of_measurement="s"
                        )
                    ),
                    probatio.Optional(
                        "buffer_soc",
                        default=float(
                            self._config.get("buffer_soc", DEFAULT_BUFFER_SOC)
                        ),
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=0, max=10, step=1, unit_of_measurement="%"
                        )
                    ),
                    probatio.Optional(
                        "max_power_inverter_limit",
                        default=float(
                            self._config.get(
                                "max_power_inverter_limit",
                                DEFAULT_MAX_POWER_INVERTER_LIMIT,
                            )
                        ),
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=100,
                            max=5000,
                            step=10,
                            unit_of_measurement="W",
                        )
                    ),
                    probatio.Optional(
                        "min_power_inverter_limit",
                        default=float(
                            self._config.get(
                                "min_power_inverter_limit",
                                DEFAULT_MIN_POWER_INVERTER_LIMIT,
                            )
                        ),
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=0,
                            max=2500,
                            step=10,
                            unit_of_measurement="W",
                        )
                    ),
                    probatio.Optional(
                        "hold_time",
                        default=int(self._config.get("hold_time", DEFAULT_HOLD_TIME)),
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=5, max=60, step=1, unit_of_measurement="s"
                        )
                    ),
                    probatio.Optional(
                        "bypass_hysteresis",
                        default=float(
                            self._config.get(
                                "bypass_hysteresis", DEFAULT_BYPASS_HYSTERESIS
                            )
                        ),
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=1,
                            max=20,
                            step=1,
                            unit_of_measurement="%",
                        )
                    ),
                }
            ),
            {"input_power_entity_tower1": self._config.get("input_power_entity_tower1")}
            if self._config.get("input_power_entity_tower1")
            else {},
        )
        return self.async_show_form(step_id="init", data_schema=schema)

    async def async_step_ev3600_tower1(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage EV3600 tower 1 options."""
        if user_input is not None:
            self._options.update(user_input)
            return await self.async_step_inverter1()

        schema = self.add_suggested_values_to_schema(
            probatio.Schema(
                {
                    probatio.Required("ev3600_charge_mode_tower1"): _entity("switch"),
                    probatio.Required("ev3600_charge_power_tower1"): _entity("sensor"),
                }
            ),
            {
                k: v
                for k, v in {
                    "ev3600_charge_mode_tower1": self._config.get(
                        "ev3600_charge_mode_tower1"
                    )
                    or None,
                    "ev3600_charge_power_tower1": self._config.get(
                        "ev3600_charge_power_tower1"
                    )
                    or None,
                }.items()
                if v is not None
            },
        )
        return self.async_show_form(step_id="ev3600_tower1", data_schema=schema)

    async def async_step_inverter1(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage inverter 1 options."""
        if user_input is not None:
            self._options["inverter1"] = user_input
            return await self.async_step_inverter2()

        inverter1 = InverterConfig.from_dict(self._config["inverter1"]).as_dict()
        schema = self.add_suggested_values_to_schema(
            probatio.Schema(
                {
                    probatio.Required("inverter_type"): INVERTER_TYPE_SELECTOR,
                    probatio.Required("control_entity"): _entity("number"),
                    probatio.Required("rated_power"): NumberSelector(
                        NumberSelectorConfig(
                            min=300, max=2500, step=100, unit_of_measurement="W"
                        )
                    ),
                    probatio.Required("switch_entity"): _entity("switch"),
                    probatio.Optional("power_sensor_entity"): _entity("sensor"),
                }
            ),
            {key: value for key, value in inverter1.items() if value is not None},
        )
        return self.async_show_form(step_id="inverter1", data_schema=schema)

    async def async_step_inverter2(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage inverter 2 options."""
        if user_input is not None:
            self._options["inverter2"] = {
                "inverter_type": "Deye",
                "rated_power": 0,
                **user_input,
            }
            return await self.async_step_tower2()

        inverter2 = InverterConfig.from_dict(
            self._config.get("inverter2", {})
        ).as_dict()
        schema = self.add_suggested_values_to_schema(
            probatio.Schema(
                {
                    probatio.Optional("inverter_type"): INVERTER_TYPE_SELECTOR,
                    probatio.Optional("control_entity"): _entity("number"),
                    probatio.Optional("rated_power"): NumberSelector(
                        NumberSelectorConfig(
                            min=0, max=2500, step=100, unit_of_measurement="W"
                        )
                    ),
                    probatio.Optional("switch_entity"): _entity("switch"),
                    probatio.Optional("power_sensor_entity"): _entity("sensor"),
                }
            ),
            {key: value for key, value in inverter2.items() if value is not None},
        )
        return self.async_show_form(step_id="inverter2", data_schema=schema)

    async def async_step_tower2(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Select the storage type for tower 2 options."""
        if user_input is not None:
            storage_type = user_input["tower2_storage_type"]
            self._options["tower2_storage_type"] = storage_type
            if storage_type == "none":
                self._options.update(
                    {
                        "tower2_enabled": False,
                        "avg_battery_soc_2": "",
                        "discharge_limit_a_2": "",
                        "discharge_limit_b_2": "",
                        "input_power_entity_tower2": "",
                        "ev3600_tower2_enabled": False,
                        "ev3600_charge_mode_tower2": "",
                        "ev3600_charge_power_tower2": "",
                        "inverter3": InverterConfig.from_dict({}).as_dict(),
                        "inverter4": InverterConfig.from_dict({}).as_dict(),
                    }
                )
                self._clear_xt500_options()
                return await self.async_step_pid()
            if storage_type == "xt500":
                return await self.async_step_tower2_xt500()
            return await self.async_step_tower2_bk215()

        schema = probatio.Schema(
            {
                probatio.Required(
                    "tower2_storage_type",
                    default=self._config.get(
                        "tower2_storage_type",
                        "bk215" if self._config.get("tower2_enabled") else "none",
                    ),
                ): TOWER2_STORAGE_TYPE_SELECTOR,
            }
        )
        return self.async_show_form(step_id="tower2", data_schema=schema)

    async def async_step_tower2_bk215(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage BK215 tower 2 options."""
        schema = self.add_suggested_values_to_schema(
            probatio.Schema(
                {
                    probatio.Required("avg_battery_soc_2"): _entity("sensor"),
                    probatio.Required("discharge_limit_a_2"): _entity("number"),
                    probatio.Required("discharge_limit_b_2"): _entity("sensor"),
                    probatio.Optional("input_power_entity_tower2"): _entity("sensor"),
                    probatio.Required("ev3600_tower2", default="no"): EV3600_SELECTOR,
                }
            ),
            {
                k: v
                for k, v in {
                    "avg_battery_soc_2": self._config.get("avg_battery_soc_2") or None,
                    "discharge_limit_a_2": self._config.get("discharge_limit_a_2")
                    or None,
                    "discharge_limit_b_2": self._config.get("discharge_limit_b_2")
                    or None,
                    "input_power_entity_tower2": self._config.get(
                        "input_power_entity_tower2"
                    )
                    or None,
                    "ev3600_tower2": "yes"
                    if self._config.get("ev3600_tower2_enabled")
                    else None,
                }.items()
                if v is not None
            },
        )

        if user_input is not None:
            self._options.update(user_input)
            self._options["tower2_enabled"] = True
            self._options["tower2_storage_type"] = "bk215"
            self._clear_xt500_options()
            self._options["input_power_entity_tower2"] = (
                user_input.get("input_power_entity_tower2") or ""
            )
            self._options["ev3600_tower2_enabled"] = (
                self._options.pop("ev3600_tower2", "no") == "yes"
            )
            if self._options["ev3600_tower2_enabled"]:
                return await self.async_step_ev3600_tower2()
            self._options["ev3600_charge_mode_tower2"] = ""
            self._options["ev3600_charge_power_tower2"] = ""
            return await self.async_step_inverter3()

        return self.async_show_form(step_id="tower2_bk215", data_schema=schema)

    async def async_step_tower2_xt500(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage XT500 tower 2 options."""
        if user_input is not None:
            self._options.update(user_input)
            self._options.update(
                {
                    "tower2_enabled": True,
                    "tower2_storage_type": "xt500",
                    "avg_battery_soc_2": user_input["xt500_soc_entity"],
                    "discharge_limit_a_2": user_input["xt500_discharge_limit_entity"],
                    "discharge_limit_b_2": user_input["xt500_discharge_limit_entity"],
                    "input_power_entity_tower2": user_input[
                        "xt500_pv_input_power_entity"
                    ],
                    "ev3600_tower2_enabled": False,
                    "ev3600_charge_mode_tower2": "",
                    "ev3600_charge_power_tower2": "",
                    "inverter3": InverterConfig.from_dict({}).as_dict(),
                    "inverter4": InverterConfig.from_dict({}).as_dict(),
                }
            )
            return await self.async_step_pid()

        schema = self.add_suggested_values_to_schema(
            probatio.Schema(
                {
                    probatio.Required("xt500_soc_entity"): _entity("sensor"),
                    probatio.Required("xt500_discharge_limit_entity"): _entity(
                        "number"
                    ),
                    probatio.Required("xt500_pv_input_power_entity"): _entity("sensor"),
                    probatio.Required("xt500_system_power_load_entity"): _entity(
                        "sensor"
                    ),
                    probatio.Required("xt500_system_power_grid_entity"): _entity(
                        "sensor"
                    ),
                    probatio.Required("xt500_grid_power_setpoint_entity"): _entity(
                        "number"
                    ),
                    probatio.Required(
                        "xt500_max_inverter_power_setpoint_entity"
                    ): _entity("number"),
                    probatio.Required(
                        "xt500_rated_power",
                        default=self._config.get(
                            "xt500_rated_power", XT500_RATED_POWER
                        ),
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=100, max=2400, step=100, unit_of_measurement="W"
                        )
                    ),
                }
            ),
            {
                key: value
                for key, value in {
                    "xt500_soc_entity": self._config.get("xt500_soc_entity"),
                    "xt500_discharge_limit_entity": self._config.get(
                        "xt500_discharge_limit_entity"
                    ),
                    "xt500_pv_input_power_entity": self._config.get(
                        "xt500_pv_input_power_entity"
                    ),
                    "xt500_system_power_load_entity": self._config.get(
                        "xt500_system_power_load_entity"
                    ),
                    "xt500_system_power_grid_entity": self._config.get(
                        "xt500_system_power_grid_entity"
                    ),
                    "xt500_grid_power_setpoint_entity": self._config.get(
                        "xt500_grid_power_setpoint_entity"
                    ),
                    "xt500_max_inverter_power_setpoint_entity": self._config.get(
                        "xt500_max_inverter_power_setpoint_entity"
                    ),
                }.items()
                if value
            },
        )
        return self.async_show_form(step_id="tower2_xt500", data_schema=schema)

    def _clear_xt500_options(self) -> None:
        """Clear XT500-only fields when tower 2 uses BK215."""
        self._options["xt500_active_latch"] = False
        self._options["xt500_soc_entity"] = ""
        self._options["xt500_discharge_limit_entity"] = ""
        self._options["xt500_pv_input_power_entity"] = ""
        self._options["xt500_system_power_load_entity"] = ""
        self._options["xt500_system_power_grid_entity"] = ""
        self._options["xt500_grid_power_setpoint_entity"] = ""
        self._options["xt500_max_inverter_power_setpoint_entity"] = ""

    async def async_step_ev3600_tower2(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage EV3600 tower 2 options."""
        if user_input is not None:
            self._options.update(user_input)
            return await self.async_step_inverter3()

        schema = self.add_suggested_values_to_schema(
            probatio.Schema(
                {
                    probatio.Required("ev3600_charge_mode_tower2"): _entity("switch"),
                    probatio.Required("ev3600_charge_power_tower2"): _entity("sensor"),
                }
            ),
            {
                k: v
                for k, v in {
                    "ev3600_charge_mode_tower2": self._config.get(
                        "ev3600_charge_mode_tower2"
                    )
                    or None,
                    "ev3600_charge_power_tower2": self._config.get(
                        "ev3600_charge_power_tower2"
                    )
                    or None,
                }.items()
                if v is not None
            },
        )
        return self.async_show_form(step_id="ev3600_tower2", data_schema=schema)

    async def async_step_inverter3(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage inverter 3 options (mandatory for tower 2)."""
        if user_input is not None:
            self._options["inverter3"] = user_input
            return await self.async_step_inverter4()

        inverter3 = InverterConfig.from_dict(
            self._config.get("inverter3", {})
        ).as_dict()
        schema = self.add_suggested_values_to_schema(
            probatio.Schema(
                {
                    probatio.Required("inverter_type"): INVERTER_TYPE_SELECTOR,
                    probatio.Required("control_entity"): _entity("number"),
                    probatio.Required("rated_power"): NumberSelector(
                        NumberSelectorConfig(
                            min=300, max=2500, step=100, unit_of_measurement="W"
                        )
                    ),
                    probatio.Required("switch_entity"): _entity("switch"),
                    probatio.Optional("power_sensor_entity"): _entity("sensor"),
                }
            ),
            {key: value for key, value in inverter3.items() if value is not None},
        )
        return self.async_show_form(step_id="inverter3", data_schema=schema)

    async def async_step_inverter4(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage optional inverter 4 options."""
        if user_input is not None:
            self._options["inverter4"] = {
                "inverter_type": "Deye",
                "rated_power": 0,
                **user_input,
            }
            return await self.async_step_pid()

        inverter4 = InverterConfig.from_dict(
            self._config.get("inverter4", {})
        ).as_dict()
        schema = self.add_suggested_values_to_schema(
            probatio.Schema(
                {
                    probatio.Optional("inverter_type"): INVERTER_TYPE_SELECTOR,
                    probatio.Optional("control_entity"): _entity("number"),
                    probatio.Optional("rated_power"): NumberSelector(
                        NumberSelectorConfig(
                            min=0, max=2500, step=100, unit_of_measurement="W"
                        )
                    ),
                    probatio.Optional("switch_entity"): _entity("switch"),
                    probatio.Optional("power_sensor_entity"): _entity("sensor"),
                }
            ),
            {key: value for key, value in inverter4.items() if value is not None},
        )
        return self.async_show_form(step_id="inverter4", data_schema=schema)

    async def async_step_pid(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage PID options."""
        if user_input is not None:
            self._options.update(user_input)
            self._options["input_power_entity_tower1"] = (
                self._options.get("input_power_entity_tower1") or ""
            )
            self._options["input_power_entity_tower2"] = (
                self._options.get("input_power_entity_tower2") or ""
            )
            options = {**dict(self._entry.options), **self._options}
            config = {**dict(self._entry.data), **options}
            options["max_power_inverter"] = min(
                float(config.get("max_power_inverter", DEFAULT_MAX_POWER_INVERTER)),
                float(
                    config.get(
                        "max_power_inverter_limit", DEFAULT_MAX_POWER_INVERTER_LIMIT
                    )
                ),
            )
            options["min_power_inverter"] = min(
                float(config.get("min_power_inverter", DEFAULT_MIN_POWER_INVERTER)),
                float(
                    config.get(
                        "min_power_inverter_limit", DEFAULT_MIN_POWER_INVERTER_LIMIT
                    )
                ),
            )
            return self.async_create_entry(title="", data=options)

        tower2 = bool(self._config.get("tower2_enabled", False))
        schema = probatio.Schema(
            {
                probatio.Optional(
                    "kp_min",
                    default=float(self._config.get("kp_min", DEFAULT_KP_MIN)),
                ): NumberSelector(NumberSelectorConfig(min=0.01, max=2.0, step=0.01)),
                probatio.Optional(
                    "kp_max",
                    default=float(
                        self._config.get(
                            "kp_max", DEFAULT_KP_MAX_2T if tower2 else DEFAULT_KP_MAX
                        )
                    ),
                ): NumberSelector(NumberSelectorConfig(min=0.05, max=3.0, step=0.01)),
                probatio.Optional(
                    "kp_error_scale",
                    default=float(
                        self._config.get("kp_error_scale", DEFAULT_KP_ERROR_SCALE)
                    ),
                ): NumberSelector(NumberSelectorConfig(min=50, max=3000, step=10)),
                probatio.Optional(
                    "ki",
                    default=float(
                        self._config.get("ki", DEFAULT_KI_2T if tower2 else DEFAULT_KI)
                    ),
                ): NumberSelector(NumberSelectorConfig(min=0.001, max=1.0, step=0.001)),
                probatio.Optional(
                    "kd",
                    default=float(
                        self._config.get("kd", DEFAULT_KD_2T if tower2 else DEFAULT_KD)
                    ),
                ): NumberSelector(NumberSelectorConfig(min=0.0, max=2.0, step=0.01)),
                probatio.Optional(
                    "kd_error_scale",
                    default=float(
                        self._config.get("kd_error_scale", DEFAULT_KD_ERROR_SCALE)
                    ),
                ): NumberSelector(NumberSelectorConfig(min=0, max=3000, step=10)),
                probatio.Optional(
                    "kd_dt_ref",
                    default=float(
                        self._config.get(
                            "kd_dt_ref",
                            DEFAULT_KD_DT_REF_2T if tower2 else DEFAULT_KD_DT_REF,
                        )
                    ),
                ): NumberSelector(NumberSelectorConfig(min=0.1, max=10.0, step=0.1)),
                probatio.Optional(
                    "kd_max",
                    default=float(self._config.get("kd_max", DEFAULT_KD_MAX)),
                ): NumberSelector(NumberSelectorConfig(min=0.0, max=100.0, step=0.01)),
            }
        )
        return self.async_show_form(step_id="pid", data_schema=schema)
