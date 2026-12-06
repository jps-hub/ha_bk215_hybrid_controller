"""Sensor platform for the BK215 hybrid controller integration."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfPower
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DOMAIN
from .controller import BK215HybridController

PARALLEL_UPDATES = 0


def _output_value_fn(attr: str) -> Callable[[BK215HybridController], float]:
    """Return a value function that reads a named float property from the controller."""

    def _fn(ctrl: BK215HybridController) -> float:
        return float(getattr(ctrl, attr))

    return _fn


@dataclass(frozen=True, kw_only=True)
class BK215HybridControllerSensorEntityDescription(SensorEntityDescription):
    """Describe a controller sensor."""

    value_fn: Callable[[BK215HybridController], Any]


SENSOR_DESCRIPTIONS: tuple[BK215HybridControllerSensorEntityDescription, ...] = (
    BK215HybridControllerSensorEntityDescription(
        key="system_state_tower1",
        name=None,
        translation_key="system_state_tower1",
        device_class=SensorDeviceClass.ENUM,
        options=[
            "inactive",
            "autolade_modus",
            "bypass",
            "inv_off",
            "inv_on",
            "soc_low",
            "failure",
            "inv1_on_inv2_failure",
            "inv2_on_inv1_failure",
            "inv1_manual",
            "inv1_manual_inv2_on",
            "inv2_manual",
            "inv2_manual_inv1_on",
            "both_manual_tower1",
        ],
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda controller: controller.state.system_state_tower1,
    ),
    BK215HybridControllerSensorEntityDescription(
        key="system_state_tower2",
        name=None,
        translation_key="system_state_tower2",
        device_class=SensorDeviceClass.ENUM,
        options=[
            "inactive",
            "autolade_modus",
            "bypass",
            "inv_off",
            "inv_on",
            "soc_low",
            "failure",
            "inv3_on_inv4_failure",
            "inv4_on_inv3_failure",
            "inv3_manual",
            "inv3_manual_inv4_on",
            "inv4_manual",
            "inv4_manual_inv3_on",
            "both_manual_tower2",
        ],
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda controller: controller.state.system_state_tower2,
    ),
    BK215HybridControllerSensorEntityDescription(
        key="system_state_xt500",
        name=None,
        translation_key="system_state_xt500",
        device_class=SensorDeviceClass.ENUM,
        options=[
            "inactive",
            "bypass",
            "soc_low",
            "failure",
            "active",
            "standby",
            "charge",
        ],
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda controller: controller.state.system_state_xt500,
    ),
    BK215HybridControllerSensorEntityDescription(
        key="last_full_charge_tower1",
        name=None,
        translation_key="last_full_charge_tower1",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda controller: controller.config.last_full_charge_tower1,
    ),
    BK215HybridControllerSensorEntityDescription(
        key="last_full_charge_tower2",
        name=None,
        translation_key="last_full_charge_tower2",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda controller: controller.config.last_full_charge_tower2,
    ),
    BK215HybridControllerSensorEntityDescription(
        key="deadband_state",
        name=None,
        translation_key="deadband_state",
        device_class=SensorDeviceClass.ENUM,
        options=["neutral", "import", "export"],
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda controller: controller.state.deadband_state,
    ),
    BK215HybridControllerSensorEntityDescription(
        key="integral_store",
        name=None,
        translation_key="integral_store",
        native_unit_of_measurement=UnitOfPower.WATT,
        suggested_display_precision=2,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda controller: controller.state.integral,
    ),
    BK215HybridControllerSensorEntityDescription(
        key="last_target_store",
        name=None,
        translation_key="last_target_store",
        native_unit_of_measurement=UnitOfPower.WATT,
        suggested_display_precision=2,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda controller: controller.state.last_target,
    ),
    BK215HybridControllerSensorEntityDescription(
        key="last_error_store",
        name=None,
        translation_key="last_error_store",
        native_unit_of_measurement=UnitOfPower.WATT,
        suggested_display_precision=2,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda controller: controller.state.last_error,
    ),
    BK215HybridControllerSensorEntityDescription(
        key="filtered_error_store",
        name=None,
        translation_key="filtered_error_store",
        native_unit_of_measurement=UnitOfPower.WATT,
        suggested_display_precision=2,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda controller: controller.state.deadband_filtered_error,
    ),
    BK215HybridControllerSensorEntityDescription(
        key="last_grid_power",
        name=None,
        translation_key="last_grid_power",
        native_unit_of_measurement=UnitOfPower.WATT,
        suggested_display_precision=1,
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda controller: controller.state.last_grid_power,
    ),
    BK215HybridControllerSensorEntityDescription(
        key="possible_system_power",
        name=None,
        translation_key="possible_system_power",
        native_unit_of_measurement=UnitOfPower.WATT,
        suggested_display_precision=0,
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda controller: controller.possible_system_power,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up controller sensors from a config entry."""
    controller: BK215HybridController = entry.runtime_data
    entities: list[BK215HybridControllerSensor] = [
        BK215HybridControllerSensor(controller, entry, description)
        for description in SENSOR_DESCRIPTIONS
        if (
            (
                description.key != "system_state_tower2"
                or (
                    controller.config.tower2_enabled
                    and controller.config.tower2_storage_type != "xt500"
                )
            )
            and (
                description.key != "last_full_charge_tower2"
                or controller.config.tower2_enabled
            )
            and (
                description.key != "system_state_xt500"
                or (
                    controller.config.tower2_enabled
                    and controller.config.tower2_storage_type == "xt500"
                )
            )
        )
    ]

    # Output value sensors — one per configured inverter, unit depends on inverter type
    for inv_num, inv_config, attr in (
        (1, controller.config.inverter1, "inverter1_last_output"),
        (2, controller.config.inverter2, "inverter2_last_output"),
        (3, controller.config.inverter3, "inverter3_last_output"),
        (4, controller.config.inverter4, "inverter4_last_output"),
    ):
        if inv_config.exists:
            key = f"inverter{inv_num}_output"
            value_attr = attr
            if inv_config.is_xt500:
                key = "xt500_output"
                value_attr = "xt500_last_output"
            unit = PERCENTAGE if inv_config.is_deye else UnitOfPower.WATT
            precision = 1 if inv_config.is_deye else 0
            entities.append(
                BK215HybridControllerSensor(
                    controller,
                    entry,
                    BK215HybridControllerSensorEntityDescription(
                        key=key,
                        name=None,
                        translation_key=key,
                        native_unit_of_measurement=unit,
                        suggested_display_precision=precision,
                        entity_registry_enabled_default=False,
                        entity_category=EntityCategory.DIAGNOSTIC,
                        value_fn=_output_value_fn(value_attr),
                    ),
                )
            )

    async_add_entities(entities)


class BK215HybridControllerSensor(SensorEntity):
    """Representation of one controller runtime sensor."""

    _attr_has_entity_name = True
    entity_description: BK215HybridControllerSensorEntityDescription

    def __init__(
        self,
        controller: BK215HybridController,
        entry: ConfigEntry,
        description: BK215HybridControllerSensorEntityDescription,
    ) -> None:
        """Initialize the sensor."""
        self.entity_description = description
        self._controller = controller
        self._attr_unique_id = f"{entry.entry_id}_{description.key}"
        self._attr_translation_key = description.translation_key
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=entry.title,
            entry_type=DeviceEntryType.SERVICE,
            manufacturer="JPS",
            model="Hybrid Controller",
        )

    @property
    def native_value(self) -> Any:
        """Return the current sensor value."""
        return self.entity_description.value_fn(self._controller)

    async def async_added_to_hass(self) -> None:
        """Register for controller state updates."""
        self.async_on_remove(
            self._controller.async_add_state_listener(self._handle_controller_update)
        )

    @callback
    def _handle_controller_update(self) -> None:
        """Handle updated controller runtime state."""
        self.async_write_ha_state()
