"""Definitions for Bambu Lab sensors added to MQTT."""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntityDescription,
)
from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.components.update import UpdateDeviceClass, UpdateEntityDescription
from homeassistant.const import (
    PERCENTAGE,
    REVOLUTIONS_PER_MINUTE,
    SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
    UnitOfInformation,
    UnitOfLength,
    UnitOfMass,
    UnitOfPower,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.typing import StateType
from homeassistant.util import dt as dt_util

try:
    from homeassistant.const import UnitOfDensity
except ImportError:
    # UnitOfDensity was introduced in Home Assistant 2026.7.
    from homeassistant.const import (
        CONCENTRATION_MICROGRAMS_PER_CUBIC_METER as _MICROGRAMS_PER_CUBIC_METER,
    )
else:
    _MICROGRAMS_PER_CUBIC_METER = UnitOfDensity.MICROGRAMS_PER_CUBIC_METER

from .const import (
    FILAMENT_DATA,
    Options,
)
from .coordinator import BambuDataUpdateCoordinator
from .pybambu.const import (
    AIRDUCT_MODES,
    AMS_CONNECTED_NOZZLES,
    AMS_DRYING_BLOCKED_REASONS,
    AMS_STATUS_OPTIONS,
    CURRENT_STAGE_OPTIONS,
    GCODE_STATE_OPTIONS,
    LASER_ENGRAVERS,
    LASER_TASK_TYPE_OPTIONS,
    PRINT_TYPE_OPTIONS,
    RACK_AMS_SLOT_COUNT,
    SDCARD_STATUS,
    SPEED_PROFILE,
    SWAPTEK_TOOL_COUNT,
    UNKNOWN_TRAY_LABEL,
    FansEnum,
    Features,
    Printers,
)
from .pybambu.utils import get_filament_name


def fan_to_percent(speed):
    percentage = (int(speed) / 15) * 100
    return math.ceil(percentage / 10) * 10


def _is_swaptek(coordinator):
    return coordinator.get_model().info.device_type in SWAPTEK_TOOL_COUNT


def _is_laser(coordinator):
    return coordinator.get_model().info.device_type in LASER_ENGRAVERS


def _has_external_storage_capacity(coordinator):
    return (
        _is_swaptek(coordinator)
        or coordinator.get_model().home_flag.reports_external_capacity
    )


def _has_printtool(coordinator, slot_id):
    return slot_id < 16 + SWAPTEK_TOOL_COUNT.get(
        coordinator.get_model().info.device_type, 0
    )


@dataclass
class BambuLabUpdateEntityDescription(UpdateEntityDescription):
    """Update entity description for Bambu Lab."""

    device_class: UpdateDeviceClass = UpdateDeviceClass.FIRMWARE
    entity_category: EntityCategory = EntityCategory.DIAGNOSTIC
    latest_ver_fn: Callable[..., str] = lambda _: None
    installed_ver_fn: Callable[..., str] = lambda _: None


@dataclass
class BambuLabSensorEntityDescriptionMixin:
    """Mixin for required keys."""

    value_fn: Callable[..., datetime | StateType]


@dataclass
class BambuLabSensorEntityDescription(
    SensorEntityDescription, BambuLabSensorEntityDescriptionMixin
):
    """Sensor entity description for Bambu Lab."""

    available_fn: Callable[..., bool] = lambda _: True
    exists_fn: Callable[..., bool] = lambda _: True
    extra_attributes: Callable[..., dict] = lambda _: {}
    icon_fn: Callable[..., str] = lambda _: None
    is_restoring: bool = False
    options_fn: Callable[..., list[str]] | None = None


AIR_PURIFIER_SENSORS: tuple[BambuLabSensorEntityDescription, ...] = (
    BambuLabSensorEntityDescription(
        key="pm25",
        translation_key="air_purifier_pm25",
        device_class=SensorDeviceClass.PM25,
        native_unit_of_measurement=_MICROGRAMS_PER_CUBIC_METER,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:air-filter",
        value_fn=lambda self: self.coordinator.get_model().air_purifier.pm,
    ),
    BambuLabSensorEntityDescription(
        key="fan_speed",
        translation_key="air_purifier_fan_speed",
        native_unit_of_measurement=REVOLUTIONS_PER_MINUTE,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:fan",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda self: self.coordinator.get_model().air_purifier.rpm,
    ),
)


@dataclass
class BambuLabAMSSensorEntityDescription(
    SensorEntityDescription, BambuLabSensorEntityDescriptionMixin
):
    """Sensor entity description for Bambu Lab."""

    available_fn: Callable[..., bool] = lambda _: True
    exists_fn: Callable[[BambuDataUpdateCoordinator, int], bool] = (
        lambda coordinator, index: True
    )
    extra_attributes: Callable[..., dict] = lambda _: {}
    icon_fn: Callable[..., str] = lambda _: None


@dataclass
class BambuLabHotendRackSensorEntityDescription(
    SensorEntityDescription, BambuLabSensorEntityDescriptionMixin
):
    """Sensor entity description for Bambu Lab Hotend Rack."""

    available_fn: Callable[..., bool] = lambda _: True
    exists_fn: Callable[..., bool] = lambda _: True
    extra_attributes: Callable[..., dict] = lambda _: {}
    icon_fn: Callable[..., str] = lambda _: None
    hotend_id: int | None = None


@dataclass
class BambuLabBinarySensorEntityDescriptionMixIn:
    """Mixin for required keys."""

    is_on_fn: Callable[..., bool]


@dataclass
class BambuLabBinarySensorEntityDescription(
    BinarySensorEntityDescription, BambuLabBinarySensorEntityDescriptionMixIn
):
    """Sensor entity description for Bambu Lab."""

    available_fn: Callable[..., bool] = lambda _: True
    exists_fn: Callable[..., bool] = lambda _: True
    extra_attributes: Callable[..., dict] = lambda _: {}


@dataclass
class BambuLabAMSBinarySensorEntityDescription(
    BinarySensorEntityDescription, BambuLabBinarySensorEntityDescriptionMixIn
):
    """Binary sensor entity description for Bambu Lab AMS."""

    available_fn: Callable[..., bool] = lambda _: True
    exists_fn: Callable[[BambuDataUpdateCoordinator, int], bool] = (
        lambda coordinator, index: True
    )
    extra_attributes: Callable[..., dict] = lambda _: {}


AMS_BINARY_SENSORS: tuple[BambuLabAMSBinarySensorEntityDescription, ...] = (
    BambuLabAMSBinarySensorEntityDescription(
        key="active_ams",
        translation_key="active_ams",
        icon="mdi:check",
        device_class=BinarySensorDeviceClass.RUNNING,
        is_on_fn=lambda self: self.coordinator.get_model().ams.data[self.index].active,
    ),
    BambuLabAMSBinarySensorEntityDescription(
        key="drying",
        translation_key="drying",
        icon="mdi:heat-wave",
        device_class=BinarySensorDeviceClass.RUNNING,
        is_on_fn=lambda self: (
            self.coordinator.get_model().ams.data[self.index].is_drying
        ),
        exists_fn=lambda coordinator, index: (
            coordinator.get_model().supports_feature(Features.AMS_DRYING)
            and coordinator.get_model().ams.data[index].can_dry
        ),
    ),
)


PRINTER_BINARY_SENSORS: tuple[BambuLabBinarySensorEntityDescription, ...] = (
    BambuLabBinarySensorEntityDescription(
        key="timelapse",
        translation_key="timelapse",
        icon="mdi:camera",
        device_class=BinarySensorDeviceClass.RUNNING,
        is_on_fn=lambda self: self.coordinator.get_model().camera.timelapse == "enable",
    ),
    BambuLabBinarySensorEntityDescription(
        key="extruder_filament_state",
        translation_key="extruder_filament_state",
        is_on_fn=lambda self: self.coordinator.get_model().info.extruder_filament_state,
    ),
    BambuLabBinarySensorEntityDescription(
        key="left_extruder_filament_state",
        translation_key="left_extruder_filament_state",
        is_on_fn=lambda self: (
            self.coordinator.get_model().info.left_extruder_filament_state
        ),
        exists_fn=lambda coordinator: coordinator.get_model().supports_feature(
            Features.DUAL_NOZZLES
        ),
    ),
    BambuLabBinarySensorEntityDescription(
        key="right_extruder_filament_state",
        translation_key="right_extruder_filament_state",
        is_on_fn=lambda self: (
            self.coordinator.get_model().info.right_extruder_filament_state
        ),
        exists_fn=lambda coordinator: coordinator.get_model().supports_feature(
            Features.DUAL_NOZZLES
        ),
    ),
    BambuLabBinarySensorEntityDescription(
        key="hms",
        translation_key="hms_errors",
        device_class=BinarySensorDeviceClass.PROBLEM,
        entity_category=EntityCategory.DIAGNOSTIC,
        is_on_fn=lambda self: self.coordinator.get_model().hms.error_count != 0,
        extra_attributes=lambda self: self.coordinator.get_model().hms.errors,
    ),
    BambuLabBinarySensorEntityDescription(
        key="print_error",
        translation_key="print_error",
        device_class=BinarySensorDeviceClass.PROBLEM,
        entity_category=EntityCategory.DIAGNOSTIC,
        is_on_fn=lambda self: self.coordinator.get_model().print_error.on != 0,
        extra_attributes=lambda self: self.coordinator.get_model().print_error.error,
    ),
    BambuLabBinarySensorEntityDescription(
        key="online",
        translation_key="online",
        device_class=BinarySensorDeviceClass.RUNNING,
        entity_category=EntityCategory.DIAGNOSTIC,
        is_on_fn=lambda self: self.coordinator.get_model().info.online,
    ),
    BambuLabBinarySensorEntityDescription(
        key="firmware_update",
        translation_key="firmware_update",
        device_class=BinarySensorDeviceClass.UPDATE,
        entity_category=EntityCategory.DIAGNOSTIC,
        is_on_fn=lambda self: self.coordinator.get_model().info.new_version_state == 1,
        exists_fn=lambda coordinator: (
            not coordinator.get_option_enabled(Options.FIRMWAREUPDATE)
        ),
    ),
    BambuLabBinarySensorEntityDescription(
        key="door_open",
        translation_key="door_open",
        device_class=BinarySensorDeviceClass.DOOR,
        entity_category=EntityCategory.DIAGNOSTIC,
        is_on_fn=lambda self: self.coordinator.get_model().info.door_open,
        exists_fn=lambda coordinator: coordinator.get_model().supports_feature(
            Features.DOOR_SENSOR
        ),
    ),
    BambuLabBinarySensorEntityDescription(
        key="p1s_upgrade_installed",
        translation_key="p1s_upgrade_installed",
        entity_category=EntityCategory.DIAGNOSTIC,
        is_on_fn=lambda self: (
            self.coordinator.get_model().home_flag.p1s_upgrade_installed
        ),
        exists_fn=lambda coordinator: (
            coordinator.get_model().info.device_type == Printers.P1P
        ),
    ),
    BambuLabBinarySensorEntityDescription(
        key="top_cover_open",
        translation_key="top_cover_open",
        device_class=BinarySensorDeviceClass.DOOR,
        entity_category=EntityCategory.DIAGNOSTIC,
        is_on_fn=lambda self: self.coordinator.get_model().info.top_cover_open,
        exists_fn=lambda coordinator: coordinator.get_model().supports_feature(
            Features.TOP_COVER_SENSOR
        ),
    ),
    BambuLabBinarySensorEntityDescription(
        key="developer_lan_mode",
        translation_key="developer_lan_mode",
        device_class=BinarySensorDeviceClass.RUNNING,
        entity_category=EntityCategory.DIAGNOSTIC,
        is_on_fn=lambda self: (
            self.coordinator.get_model().supports_feature(
                Features.MQTT_ENCRYPTION_FIRMWARE
            )
            and not self.coordinator.get_model().print_fun.mqtt_signature_required
        ),
    ),
    BambuLabBinarySensorEntityDescription(
        key="mqtt_encryption",
        translation_key="mqtt_encryption",
        device_class=BinarySensorDeviceClass.RUNNING,
        entity_category=EntityCategory.DIAGNOSTIC,
        is_on_fn=lambda self: self.coordinator.get_model().supports_feature(
            Features.MQTT_ENCRYPTION_FIRMWARE
        ),
    ),
    BambuLabBinarySensorEntityDescription(
        key="hybrid_mode_blocks_control",
        translation_key="hybrid_mode_blocks_control",
        device_class=BinarySensorDeviceClass.RUNNING,
        entity_category=EntityCategory.DIAGNOSTIC,
        is_on_fn=lambda self: self.coordinator.get_model().info.is_hybrid_mode_blocking,
    ),
)

PRINTER_SENSORS: tuple[BambuLabSensorEntityDescription, ...] = (
    BambuLabSensorEntityDescription(
        key="mqtt_mode",
        translation_key="mqtt_mode",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=SensorDeviceClass.ENUM,
        options=["bambu_cloud", "local"],
        value_fn=lambda self: self.coordinator.get_model().info.mqtt_mode,
    ),
    BambuLabSensorEntityDescription(
        key="tool_module",
        translation_key="tool_module",
        icon="mdi:printer-3d-nozzle",
        device_class=SensorDeviceClass.ENUM,
        options=["none", "laser10", "laser40", "cutter"],
        value_fn=lambda self: self.coordinator.get_model().extruder_tool.state,
        exists_fn=lambda coordinator: coordinator.get_model().supports_feature(
            Features.EXTRUDER_TOOL
        ),
    ),
    BambuLabSensorEntityDescription(
        key="processing_material",
        translation_key="processing_material",
        icon="mdi:texture-box",
        value_fn=lambda self: self.coordinator.get_model().processing_2d.material,
        exists_fn=lambda coordinator: (
            coordinator.get_model().supports_feature(Features.EXTRUDER_TOOL)
            or _is_laser(coordinator)
        ),
    ),
    BambuLabSensorEntityDescription(
        key="check_in_remaining",
        translation_key="check_in_remaining",
        icon="mdi:timer-alert-outline",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        value_fn=lambda self: (
            self.coordinator.get_model().processing_2d.check_in_remaining
        ),
        available_fn=lambda self: (
            self.coordinator.get_model().processing_2d.check_in_required
        ),
        exists_fn=lambda coordinator: (
            coordinator.get_model().supports_feature(Features.EXTRUDER_TOOL)
            or _is_laser(coordinator)
        ),
    ),
    BambuLabSensorEntityDescription(
        key="wifi_signal",
        translation_key="wifi_signal",
        native_unit_of_measurement=SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
        device_class=SensorDeviceClass.SIGNAL_STRENGTH,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda self: self.coordinator.get_model().info.wifi_signal,
    ),
    BambuLabSensorEntityDescription(
        key="bed_temp",
        translation_key="bed_temp",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        suggested_unit_of_measurement=UnitOfTemperature.CELSIUS,
        suggested_display_precision=0,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda self: self.coordinator.get_model().temperature.bed_temp,
    ),
    BambuLabSensorEntityDescription(
        key="target_bed_temp",
        translation_key="target_bed_temp",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        suggested_unit_of_measurement=UnitOfTemperature.CELSIUS,
        suggested_display_precision=0,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda self: self.coordinator.get_model().temperature.target_bed_temp,
    ),
    BambuLabSensorEntityDescription(
        key="chamber_temp",
        translation_key="chamber_temp",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        suggested_unit_of_measurement=UnitOfTemperature.CELSIUS,
        suggested_display_precision=0,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda self: self.coordinator.get_model().temperature.chamber_temp,
        exists_fn=lambda coordinator: coordinator.get_model().supports_feature(
            Features.CHAMBER_TEMPERATURE
        ),
    ),
    BambuLabSensorEntityDescription(
        key="target_chamber_temp",
        translation_key="target_chamber_temp",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        suggested_unit_of_measurement=UnitOfTemperature.CELSIUS,
        suggested_display_precision=0,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda self: (
            self.coordinator.get_model().temperature.target_chamber_temp
        ),
        exists_fn=lambda coordinator: coordinator.get_model().supports_feature(
            Features.ACTIVE_CHAMBER_HEATER
        ),
    ),
    BambuLabSensorEntityDescription(
        key="nozzle_temp",
        translation_key="nozzle_temp",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        suggested_unit_of_measurement=UnitOfTemperature.CELSIUS,
        suggested_display_precision=0,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:printer-3d-nozzle",
        value_fn=lambda self: (
            self.coordinator.get_model().temperature.active_nozzle_temperature
        ),
    ),
    BambuLabSensorEntityDescription(
        key="target_nozzle_temp",
        translation_key="target_nozzle_temp",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        suggested_unit_of_measurement=UnitOfTemperature.CELSIUS,
        suggested_display_precision=0,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:printer-3d-nozzle",
        value_fn=lambda self: (
            self.coordinator.get_model().temperature.active_nozzle_target_temperature
        ),
    ),
    BambuLabSensorEntityDescription(
        key="left_nozzle_temp",
        translation_key="left_nozzle_temp",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        suggested_unit_of_measurement=UnitOfTemperature.CELSIUS,
        suggested_display_precision=0,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:printer-3d-nozzle",
        value_fn=lambda self: (
            self.coordinator.get_model().temperature.left_nozzle_temperature
        ),
        exists_fn=lambda coordinator: coordinator.get_model().supports_feature(
            Features.DUAL_NOZZLES
        ),
    ),
    BambuLabSensorEntityDescription(
        key="left_target_nozzle_temp",
        translation_key="left_target_nozzle_temp",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        suggested_unit_of_measurement=UnitOfTemperature.CELSIUS,
        suggested_display_precision=0,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:printer-3d-nozzle",
        value_fn=lambda self: (
            self.coordinator.get_model().temperature.left_nozzle_target_temperature
        ),
        exists_fn=lambda coordinator: coordinator.get_model().supports_feature(
            Features.DUAL_NOZZLES
        ),
    ),
    BambuLabSensorEntityDescription(
        key="right_nozzle_temp",
        translation_key="right_nozzle_temp",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        suggested_unit_of_measurement=UnitOfTemperature.CELSIUS,
        suggested_display_precision=0,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:printer-3d-nozzle",
        value_fn=lambda self: (
            self.coordinator.get_model().temperature.right_nozzle_temperature
        ),
        exists_fn=lambda coordinator: coordinator.get_model().supports_feature(
            Features.DUAL_NOZZLES
        ),
    ),
    BambuLabSensorEntityDescription(
        key="right_target_nozzle_temp",
        translation_key="right_target_nozzle_temp",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        suggested_unit_of_measurement=UnitOfTemperature.CELSIUS,
        suggested_display_precision=0,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:printer-3d-nozzle",
        value_fn=lambda self: (
            self.coordinator.get_model().temperature.right_nozzle_target_temperature
        ),
        exists_fn=lambda coordinator: coordinator.get_model().supports_feature(
            Features.DUAL_NOZZLES
        ),
    ),
    # aux = left (default)
    BambuLabSensorEntityDescription(
        key="aux_fan_speed",
        translation_key="left_aux_fan_speed",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:fan",
        value_fn=lambda self: self.coordinator.get_model().fans.get_fan_speed(
            FansEnum.AUXILIARY
        ),
        exists_fn=lambda coordinator: (
            coordinator.get_model().supports_feature(Features.AUX_FAN)
            and not coordinator.get_model().supports_feature(Features.SWAPPED_AUX_FAN)
        ),
    ),
    # aux = right (swaptek)
    BambuLabSensorEntityDescription(
        key="aux_fan_speed",
        translation_key="right_aux_fan_speed",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:fan",
        value_fn=lambda self: self.coordinator.get_model().fans.get_fan_speed(
            FansEnum.AUXILIARY
        ),
        exists_fn=lambda coordinator: (
            coordinator.get_model().supports_feature(Features.AUX_FAN)
            and coordinator.get_model().supports_feature(Features.SWAPPED_AUX_FAN)
        ),
    ),
    # secondary = right (default)
    BambuLabSensorEntityDescription(
        key="secondary_aux_fan_speed",
        translation_key="right_aux_fan_speed",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:fan",
        value_fn=lambda self: self.coordinator.get_model().fans.get_fan_speed(
            FansEnum.SECONDARY_AUXILIARY
        ),
        exists_fn=lambda coordinator: (
            coordinator.get_model().supports_feature(Features.SECONDARY_AUX_FAN)
            and not coordinator.get_model().supports_feature(Features.SWAPPED_AUX_FAN)
        ),
    ),
    # secondary = left (swaptek)
    BambuLabSensorEntityDescription(
        key="secondary_aux_fan_speed",
        translation_key="left_aux_fan_speed",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:fan",
        value_fn=lambda self: self.coordinator.get_model().fans.get_fan_speed(
            FansEnum.SECONDARY_AUXILIARY
        ),
        exists_fn=lambda coordinator: (
            coordinator.get_model().supports_feature(Features.SECONDARY_AUX_FAN)
            and coordinator.get_model().supports_feature(Features.SWAPPED_AUX_FAN)
        ),
    ),
    BambuLabSensorEntityDescription(
        key="chamber_fan_speed",
        translation_key="exhaust_fan_speed",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:fan",
        value_fn=lambda self: self.coordinator.get_model().fans.get_fan_speed(
            FansEnum.CHAMBER
        ),
        exists_fn=lambda coordinator: coordinator.get_model().supports_feature(
            Features.CHAMBER_FAN
        ),
    ),
    BambuLabSensorEntityDescription(
        key="ams3h_chamber_fan_speed",
        translation_key="chamber_fan_speed",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:fan",
        value_fn=lambda self: self.coordinator.get_model().fans.get_fan_speed(
            FansEnum.AMS3H_CHAMBER
        ),
        exists_fn=lambda coordinator: (
            coordinator.get_model().info.device_type == Printers.H3C
        ),
    ),
    BambuLabSensorEntityDescription(
        key="cooling_fan_speed",
        translation_key="part_fan_speed",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:fan",
        value_fn=lambda self: self.coordinator.get_model().fans.get_fan_speed(
            FansEnum.PART_COOLING
        ),
    ),
    BambuLabSensorEntityDescription(
        key="heatbreak_fan_speed",
        translation_key="heatbreak_fan_speed",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:fan",
        value_fn=lambda self: self.coordinator.get_model().fans.get_fan_speed(
            FansEnum.HEATBREAK
        ),
    ),
    BambuLabSensorEntityDescription(
        key="model_download_percentage",
        translation_key="model_download_percentage",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:percent",
        value_fn=lambda self: (
            self.coordinator.get_model().print_job.model_download_percentage
        ),
    ),
    BambuLabSensorEntityDescription(
        key="video_download_percentage",
        translation_key="video_download_percentage",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:percent",
        value_fn=lambda self: (
            self.coordinator.get_model().print_job.video_download_percentage
        ),
    ),
    BambuLabSensorEntityDescription(
        key="speed_profile",
        translation_key="speed_profile",
        icon="mdi:speedometer",
        value_fn=lambda self: self.coordinator.get_model().speed.name,
        extra_attributes=lambda self: {
            "modifier": self.coordinator.get_model().speed.modifier
        },
        device_class=SensorDeviceClass.ENUM,
        options=[speed for i, speed in SPEED_PROFILE.items()],
    ),
    BambuLabSensorEntityDescription(
        key="airduct_mode",
        translation_key="airduct_mode",
        icon="mdi:air-filter",
        device_class=SensorDeviceClass.ENUM,
        options_fn=lambda coordinator: (
            coordinator.get_model().info.airduct_modes_available
            or ["cooling", "heating"]
        ),
        value_fn=lambda self: AIRDUCT_MODES.get(
            self.coordinator.get_model().info.airduct_mode, AIRDUCT_MODES[0]
        ),
        exists_fn=lambda coordinator: coordinator.get_model().supports_feature(
            Features.AIRDUCT_MODE
        ),
    ),
    BambuLabSensorEntityDescription(
        key="stage",
        translation_key="stage",
        icon="mdi:file-tree",
        value_fn=lambda self: (
            "offline"
            if not self.coordinator.get_model().info.online
            else self.coordinator.get_model().stage.description
        ),
        extra_attributes=lambda self: self.coordinator.get_model().stage.attributes,
        device_class=SensorDeviceClass.ENUM,
        options=CURRENT_STAGE_OPTIONS + ["offline"],
    ),
    BambuLabSensorEntityDescription(
        key="print_progress",
        translation_key="print_progress",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:progress-clock",
        value_fn=lambda self: self.coordinator.get_model().print_job.print_percentage,
    ),
    BambuLabSensorEntityDescription(
        key="print_status",
        translation_key="print_status",
        icon="mdi:list-status",
        value_fn=lambda self: (
            "offline"
            if not self.coordinator.get_model().info.online
            else self.coordinator.get_model().print_job.gcode_state.lower()
        ),
        device_class=SensorDeviceClass.ENUM,
        options=GCODE_STATE_OPTIONS + ["offline"],
    ),
    BambuLabSensorEntityDescription(
        key="printable_objects",
        translation_key="printable_objects",
        icon="mdi:cube-unfolded",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda self: len(
            self.coordinator.get_model().print_job.get_printable_objects
        ),
        extra_attributes=lambda self: {
            "objects": self.coordinator.get_model().print_job.get_printable_objects
        },
    ),
    BambuLabSensorEntityDescription(
        key="sdcard_status",
        translation_key="sdcard_status",
        icon="mdi:list-status",
        value_fn=lambda self: self.coordinator.get_model().home_flag.sdcard_status,
        device_class=SensorDeviceClass.ENUM,
        entity_category=EntityCategory.DIAGNOSTIC,
        extra_attributes=lambda self: (
            {
                "reported_storage": self.coordinator.get_model().home_flag.reported_storage
            }
            if _is_swaptek(self.coordinator)
            else {}
        ),
        options=SDCARD_STATUS,
    ),
    BambuLabSensorEntityDescription(
        key="external_storage_connection",
        translation_key="external_storage_connection",
        icon="mdi:usb-flash-drive",
        device_class=SensorDeviceClass.ENUM,
        options=["connected", "disconnected"],
        exists_fn=_is_swaptek,
        value_fn=lambda self: (
            None
            if self.coordinator.get_model().home_flag.usb_connected is None
            else "connected"
            if self.coordinator.get_model().home_flag.usb_connected
            else "disconnected"
        ),
    ),
    BambuLabSensorEntityDescription(
        key="skipped_objects",
        translation_key="skipped_objects",
        icon="mdi:cube-unfolded",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda self: len(
            self.coordinator.get_model().print_job.get_skipped_objects
        ),
        extra_attributes=lambda self: {
            "objects": self.coordinator.get_model().print_job.get_skipped_objects
        },
    ),
    BambuLabSensorEntityDescription(
        key="start_time",
        translation_key="start_time",
        icon="mdi:clock",
        device_class=SensorDeviceClass.TIMESTAMP,
        available_fn=lambda self: True,
        value_fn=lambda self: self._start_time_value_fn(),
        is_restoring=True,
    ),
    BambuLabSensorEntityDescription(
        key="remaining_time",
        translation_key="remaining_time",
        icon="mdi:timer-sand",
        native_unit_of_measurement=UnitOfTime.MINUTES,
        suggested_unit_of_measurement=UnitOfTime.HOURS,
        suggested_display_precision=3,
        device_class=SensorDeviceClass.DURATION,
        value_fn=lambda self: self.coordinator.get_model().print_job.remaining_time,
    ),
    BambuLabSensorEntityDescription(
        key="print_elapsed_time",
        translation_key="print_elapsed_time",
        icon="mdi:timer-outline",
        native_unit_of_measurement=UnitOfTime.MINUTES,
        suggested_unit_of_measurement=UnitOfTime.HOURS,
        suggested_display_precision=3,
        device_class=SensorDeviceClass.DURATION,
        value_fn=lambda self: self.coordinator.get_model().print_job.elapsed_time,
    ),
    BambuLabSensorEntityDescription(
        key="last_timelapse",
        translation_key="last_timelapse",
        icon="mdi:filmstrip",
        available_fn=lambda self: True,
        value_fn=lambda self: (
            self.coordinator.get_model().print_job.model_cache.last_timelapse_name
        ),
        extra_attributes=lambda self: {
            "path": self.coordinator.get_model().print_job.model_cache.last_timelapse_path,
            "url": self.coordinator.get_local_media_url(
                self.coordinator.get_model().print_job.model_cache.last_timelapse_path
            ),
        },
        entity_registry_enabled_default=False,
    ),
    BambuLabSensorEntityDescription(
        key="end_time",
        translation_key="end_time",
        icon="mdi:clock",
        device_class=SensorDeviceClass.TIMESTAMP,
        available_fn=lambda self: True,
        value_fn=lambda self: (
            dt_util.as_utc(self.coordinator.get_model().print_job.end_time)
            if self.coordinator.get_model().print_job.end_time is not None
            else None
        ),
    ),
    BambuLabSensorEntityDescription(
        key="total_usage_hours",
        translation_key="total_usage_hours",
        icon="mdi:clock",
        state_class=SensorStateClass.TOTAL_INCREASING,
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.HOURS,
        suggested_display_precision=0,
        entity_category=EntityCategory.DIAGNOSTIC,
        available_fn=lambda self: (
            self.coordinator.get_model().info.usage_hours is not None
        ),
        value_fn=lambda self: self.coordinator.get_model().info.usage_hours,
    ),
    BambuLabSensorEntityDescription(
        key="current_layer",
        translation_key="current_layer",
        icon="mdi:printer-3d-nozzle",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda self: self.coordinator.get_model().print_job.current_layer,
    ),
    BambuLabSensorEntityDescription(
        key="total_layers",
        translation_key="total_layers",
        icon="mdi:printer-3d-nozzle",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda self: self.coordinator.get_model().print_job.total_layers,
    ),
    BambuLabSensorEntityDescription(
        key="gcode_file",
        translation_key="gcode_file",
        available_fn=lambda self: True,
        value_fn=lambda self: (
            self.coordinator.get_model().print_job.gcode_file
            if self.coordinator.get_model().print_job.gcode_file != ""
            else None
        ),
        icon_fn=lambda self: self.coordinator.get_model().print_job.file_type_icon,
        entity_registry_enabled_default=False,
    ),
    BambuLabSensorEntityDescription(
        key="gcode_file_downloaded",
        translation_key="gcode_file_downloaded",
        available_fn=lambda self: True,
        value_fn=lambda self: (
            self.coordinator.get_model().print_job.gcode_file_downloaded
            if self.coordinator.get_model().print_job.gcode_file_downloaded != ""
            else None
        ),
        icon_fn=lambda self: self.coordinator.get_model().print_job.file_type_icon,
        entity_registry_enabled_default=False,
    ),
    BambuLabSensorEntityDescription(
        key="subtask_name",
        translation_key="subtask_name",
        value_fn=lambda self: self.coordinator.get_model().print_job.task_name,
        icon_fn=lambda self: self.coordinator.get_model().print_job.file_type_icon,
        extra_attributes=lambda self: {
            "ams_mapping": self.coordinator.get_model().print_job.get_ams_mapping
        },
    ),
    BambuLabSensorEntityDescription(
        key="print_type",
        translation_key="print_type",
        value_fn=lambda self: self.coordinator.get_model().print_job.print_type,
        icon_fn=lambda self: self.coordinator.get_model().print_job.file_type_icon,
        options=PRINT_TYPE_OPTIONS,
        device_class=SensorDeviceClass.ENUM,
    ),
    BambuLabSensorEntityDescription(
        key="name",
        translation_key="printer_name",
        value_fn=lambda self: self.coordinator.config_entry.options.get("name"),
        exists_fn=lambda coordinator: (
            coordinator.config_entry.options.get("name") is not None
        ),
    ),
    BambuLabSensorEntityDescription(
        key="print_length",
        translation_key="print_length",
        native_unit_of_measurement=UnitOfLength.METERS,
        suggested_unit_of_measurement=UnitOfLength.METERS,
        suggested_display_precision=2,
        device_class=SensorDeviceClass.DISTANCE,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:file",
        value_fn=lambda self: self.coordinator.get_model().print_job.print_length,
        extra_attributes=lambda self: (
            self.coordinator.get_model().print_job.get_print_lengths
        ),
    ),
    BambuLabSensorEntityDescription(
        key="print_bed_type",
        translation_key="print_bed_type",
        icon="mdi:file",
        value_fn=lambda self: self.coordinator.get_model().print_job.print_bed_type,
    ),
    BambuLabSensorEntityDescription(
        key="print_weight",
        translation_key="print_weight",
        native_unit_of_measurement=UnitOfMass.GRAMS,
        suggested_unit_of_measurement=UnitOfMass.GRAMS,
        suggested_display_precision=1,
        device_class=SensorDeviceClass.WEIGHT,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:file",
        value_fn=lambda self: self.coordinator.get_model().print_job.print_weight,
        extra_attributes=lambda self: (
            self.coordinator.get_model().print_job.get_print_weights
        ),
    ),
    BambuLabSensorEntityDescription(
        key="active_tray",
        translation_key="active_tray",
        icon="mdi:printer-3d-nozzle",
        value_fn=lambda self: (
            "none"
            if self.coordinator.get_model().ams.active_tray is None
            else self.coordinator.get_model().ams.active_tray.name
        ),
        extra_attributes=lambda self: _active_tray_attributes(
            self.coordinator.get_model()
        ),
        # Dual-nozzle printers without an AMS still switch between their two external spools.
        exists_fn=lambda coordinator: (
            coordinator.get_model().supports_feature(Features.AMS)
            or coordinator.get_model().supports_feature(Features.DUAL_NOZZLES)
        ),
    ),
    BambuLabSensorEntityDescription(
        key="filament_change_status",
        translation_key="filament_change_status",
        icon="mdi:swap-horizontal",
        device_class=SensorDeviceClass.ENUM,
        options=AMS_STATUS_OPTIONS,
        value_fn=lambda self: self.coordinator.get_model().ams.status,
    ),
    BambuLabSensorEntityDescription(
        key="nozzle_diameter",
        translation_key="nozzle_diameter",
        native_unit_of_measurement=UnitOfLength.MILLIMETERS,
        suggested_unit_of_measurement=UnitOfLength.MILLIMETERS,
        suggested_display_precision=1,
        device_class=SensorDeviceClass.DISTANCE,
        icon="mdi:printer-3d-nozzle",
        value_fn=lambda self: self.coordinator.get_model().info.active_nozzle_diameter,
    ),
    BambuLabSensorEntityDescription(
        key="nozzle_type",
        translation_key="nozzle_type",
        icon="mdi:printer-3d-nozzle",
        value_fn=lambda self: self.coordinator.get_model().info.active_nozzle_type,
    ),
    BambuLabSensorEntityDescription(
        key="left_nozzle_diameter",
        translation_key="left_nozzle_diameter",
        native_unit_of_measurement=UnitOfLength.MILLIMETERS,
        suggested_unit_of_measurement=UnitOfLength.MILLIMETERS,
        suggested_display_precision=1,
        device_class=SensorDeviceClass.DISTANCE,
        icon="mdi:printer-3d-nozzle",
        value_fn=lambda self: self.coordinator.get_model().info.left_nozzle_diameter,
        exists_fn=lambda coordinator: coordinator.get_model().supports_feature(
            Features.DUAL_NOZZLES
        ),
    ),
    BambuLabSensorEntityDescription(
        key="left_nozzle_type",
        translation_key="left_nozzle_type",
        icon="mdi:printer-3d-nozzle",
        value_fn=lambda self: self.coordinator.get_model().info.left_nozzle_type,
        exists_fn=lambda coordinator: coordinator.get_model().supports_feature(
            Features.DUAL_NOZZLES
        ),
    ),
    BambuLabSensorEntityDescription(
        key="right_nozzle_diameter",
        translation_key="right_nozzle_diameter",
        native_unit_of_measurement=UnitOfLength.MILLIMETERS,
        suggested_unit_of_measurement=UnitOfLength.MILLIMETERS,
        suggested_display_precision=1,
        device_class=SensorDeviceClass.DISTANCE,
        icon="mdi:printer-3d-nozzle",
        value_fn=lambda self: self.coordinator.get_model().info.right_nozzle_diameter,
        exists_fn=lambda coordinator: coordinator.get_model().supports_feature(
            Features.DUAL_NOZZLES
        ),
    ),
    BambuLabSensorEntityDescription(
        key="right_nozzle_type",
        translation_key="right_nozzle_type",
        icon="mdi:printer-3d-nozzle",
        value_fn=lambda self: self.coordinator.get_model().info.right_nozzle_type,
        exists_fn=lambda coordinator: coordinator.get_model().supports_feature(
            Features.DUAL_NOZZLES
        ),
    ),
    BambuLabSensorEntityDescription(
        key="active_nozzle",
        translation_key="active_nozzle",
        icon="mdi:printer-3d-nozzle",
        device_class=SensorDeviceClass.ENUM,
        options=["left", "right"],
        value_fn=lambda self: self.coordinator.get_model().extruder.active_nozzle,
        exists_fn=lambda coordinator: coordinator.get_model().supports_feature(
            Features.DUAL_NOZZLES
        ),
    ),
    BambuLabSensorEntityDescription(
        key="ip_address",
        translation_key="ip_address",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda self: self.coordinator.get_model().info.ip_address,
    ),
    BambuLabSensorEntityDescription(
        key="serial",
        translation_key="serial",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:identifier",
        value_fn=lambda self: self.coordinator.get_model().info.serial,
    ),
)


PRINTER_SENSORS += tuple(
    BambuLabSensorEntityDescription(
        key=f"external_storage_{metric}",
        translation_key=f"external_storage_{metric}",
        icon="mdi:usb-flash-drive",
        device_class=SensorDeviceClass.DATA_SIZE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfInformation.KIBIBYTES,
        suggested_unit_of_measurement=UnitOfInformation.GIBIBYTES,
        suggested_display_precision=2,
        exists_fn=_has_external_storage_capacity,
        value_fn=lambda self, key=metric: (
            self.coordinator.get_model().home_flag.usb_capacity_kib(key)
        ),
        extra_attributes=lambda self: {"source": "device.cam.tl_external_*_kb"},
    )
    for metric in ("total", "used", "free")
)


def _track_switch_attributes(model, input_index: int) -> dict:
    location = model.track_switch.input_tray(input_index)
    if location is None:
        return {}
    ams_index, tray_index = location
    attributes = {"ams_index": ams_index, "tray_index": tray_index}
    ams = model.ams.data.get(ams_index)
    if ams is not None and tray_index < len(ams.tray):
        tray = ams.tray[tray_index]
        attributes |= {"name": tray.name, "type": tray.type, "color": f"#{tray.color}"}
    return attributes


def _track_switch_sensor(input_index: int) -> BambuLabSensorEntityDescription:
    return BambuLabSensorEntityDescription(
        key=f"track_switch_input_{input_index + 1}",
        translation_key="track_switch_input",
        translation_placeholders={"input_number": str(input_index + 1)},
        icon="mdi:source-branch",
        device_class=SensorDeviceClass.ENUM,
        options=["left", "right", "empty"],
        value_fn=lambda self: self.coordinator.get_model().track_switch.input_nozzle(
            input_index
        ),
        extra_attributes=lambda self: _track_switch_attributes(
            self.coordinator.get_model(), input_index
        ),
        available_fn=lambda self: self.coordinator.get_model().track_switch.installed,
        exists_fn=lambda coordinator: coordinator.get_model().track_switch.installed,
    )


PRINTER_SENSORS: tuple[BambuLabSensorEntityDescription, ...] = PRINTER_SENSORS + tuple(
    _track_switch_sensor(input_index) for input_index in range(2)
)


def _tray_sensor_attributes(model, tray, ams_index: int, tray_index: int) -> dict:
    """Attributes of the Active tray and extruder tray sensors."""
    k_value = {"k_value": tray.k} if model.supports_feature(Features.K_VALUE) else {}
    return {
        "ams_index": ams_index,
        "bed_temp": tray.bed_temp,
        "color": f"#{tray.color}",
        "color_name": tray.color_name,
        "cols": [f"#{c}" for c in tray.cols],
        "ctype": tray.ctype,
        "dry_temp": tray.dry_temp,
        "dry_time": tray.dry_time,
        "filament_id": tray.idx,
        **k_value,
        "tray_weight": tray.tray_weight,
        "name": tray.name,
        "nozzle_temp_min": tray.nozzle_temp_min,
        "nozzle_temp_max": tray.nozzle_temp_max,
        "remain": tray.remain,
        "remain_enabled": tray.remain_enabled,
        "remaining_weight_g": tray.remaining_weight_g,
        "tag_uid": tray.tag_uid,
        "tray_index": tray_index,
        "tray_uuid": tray.tray_uuid,
        "type": _get_display_filament_type(tray.idx, tray.type),
    }


def _active_tray_attributes(model) -> dict:
    tray = model.ams.active_tray
    if tray is None:
        return {}
    return _tray_sensor_attributes(
        model, tray, model.ams.active_ams_index, model.ams.active_tray_index
    )


def _extruder_tray_attributes(model, extruder_id: int) -> dict:
    tray = model.ams.extruder_loaded_tray(extruder_id)
    if tray is None:
        return {}
    ams_index, tray_index = model.ams.extruder_ams_slot(extruder_id)
    return _tray_sensor_attributes(model, tray, ams_index, tray_index)


def _extruder_tray_name(model, extruder_id: int) -> str:
    tray = model.ams.extruder_loaded_tray(extruder_id)
    return "none" if tray is None else tray.name


def _extruder_tray_sensor(
    extruder_id: int, side: str
) -> BambuLabSensorEntityDescription:
    """The tray loaded into one extruder of a dual-nozzle printer, printing or not."""
    return BambuLabSensorEntityDescription(
        key=f"{side}_extruder_tray",
        translation_key=f"{side}_extruder_tray",
        icon="mdi:printer-3d-nozzle",
        value_fn=lambda self: _extruder_tray_name(
            self.coordinator.get_model(), extruder_id
        ),
        extra_attributes=lambda self: _extruder_tray_attributes(
            self.coordinator.get_model(), extruder_id
        ),
        exists_fn=lambda coordinator: coordinator.get_model().supports_feature(
            Features.DUAL_NOZZLES
        ),
    )


# Extruder 0 is the right one and 1 the left one.
PRINTER_SENSORS = PRINTER_SENSORS + (
    _extruder_tray_sensor(1, "left"),
    _extruder_tray_sensor(0, "right"),
)

VIRTUAL_TRAY_BINARY_SENSORS: tuple[BambuLabSensorEntityDescription, ...] = (
    BambuLabBinarySensorEntityDescription(
        key="active_ams",
        translation_key="active_ams",
        icon="mdi:check",
        device_class=BinarySensorDeviceClass.RUNNING,
        is_on_fn=lambda self: (
            self.coordinator.get_model().external_spool[self.index].active
        ),
    ),
)


def _external_spool_attributes(model, spool_index: int) -> dict:
    spool = model.external_spool[spool_index]
    return {
        "active": spool.active,
        "bed_temp": spool.bed_temp,
        "color": f"#{spool.color}",
        "color_name": spool.color_name,
        "cols": [f"#{c}" for c in spool.cols],
        "ctype": spool.ctype,
        "dry_temp": spool.dry_temp,
        "dry_time": spool.dry_time,
        "empty": spool.empty,
        "in_extruder": spool.in_extruder,
        "unknown": spool.unknown,
        "state": spool.state,
        "filament_id": spool.idx,
        **({"k_value": spool.k} if model.supports_feature(Features.K_VALUE) else {}),
        "tray_weight": spool.tray_weight,
        "name": spool.name,
        "nozzle_temp_min": spool.nozzle_temp_min,
        "nozzle_temp_max": spool.nozzle_temp_max,
        "remain": spool.remain,
        "remain_enabled": spool.remain_enabled,
        "tag_uid": spool.tag_uid,
        "tray_uuid": spool.tray_uuid,
        "type": _get_display_filament_type(spool.idx, spool.type),
    }


VIRTUAL_TRAY_SENSORS: tuple[BambuLabSensorEntityDescription, ...] = (
    BambuLabSensorEntityDescription(
        key="external_spool",
        translation_key="external_spool",
        icon="mdi:printer-3d-nozzle",
        value_fn=lambda self: (
            self.coordinator.get_model().external_spool[self.index].name
        ),
        extra_attributes=lambda self: _external_spool_attributes(
            self.coordinator.get_model(), self.index
        ),
    ),
)


# Bambu Lab R1 laser (#2552). Read-only: built from one R1's captures on firmware 01.01.01.00.
# Raw values are passed through where the captures didn't pin down a meaning or a unit.
LASER_SENSORS: tuple[BambuLabSensorEntityDescription, ...] = (
    BambuLabSensorEntityDescription(
        key="laser_task_type",
        translation_key="laser_task_type",
        icon="mdi:laser-pointer",
        device_class=SensorDeviceClass.ENUM,
        options=LASER_TASK_TYPE_OPTIONS,
        value_fn=lambda self: self.coordinator.get_model().laser.task_type_name,
    ),
    BambuLabSensorEntityDescription(
        key="laser_stage_progress",
        translation_key="laser_stage_progress",
        icon="mdi:progress-clock",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda self: self.coordinator.get_model().laser.stage_progress,
    ),
    BambuLabSensorEntityDescription(
        key="laser_stage_remaining_time",
        translation_key="laser_stage_remaining_time",
        icon="mdi:timer-sand",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        value_fn=lambda self: self.coordinator.get_model().laser.stage_remaining_time,
    ),
    BambuLabSensorEntityDescription(
        # device.fan. Units unknown: 1600 while a job runs, 944 as it winds down, then 0.
        key="laser_exhaust_fan",
        translation_key="laser_exhaust_fan",
        icon="mdi:fan",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda self: self.coordinator.get_model().laser.exhaust_fan_speed,
    ),
    BambuLabSensorEntityDescription(
        # device.water_cool.state, raw: seen 1 idle, 2 while running, 4 briefly after.
        key="water_cooling_state",
        translation_key="water_cooling_state",
        icon="mdi:water-pump",
        value_fn=lambda self: self.coordinator.get_model().laser.water_cooling_state,
    ),
    BambuLabSensorEntityDescription(
        key="water_temperature",
        translation_key="water_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        suggested_display_precision=1,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda self: self.coordinator.get_model().laser.water_temperature,
    ),
    BambuLabSensorEntityDescription(
        # device.water_cool.flow_rate. Units unknown: 0 idle, about 2000 while running.
        key="water_flow_rate",
        translation_key="water_flow_rate",
        icon="mdi:waves-arrow-right",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda self: self.coordinator.get_model().laser.water_flow_rate,
    ),
    BambuLabSensorEntityDescription(
        # device.water_cool.water_level, raw. Read 0 in every capture.
        key="water_level",
        translation_key="water_level",
        icon="mdi:waves",
        value_fn=lambda self: self.coordinator.get_model().laser.water_level,
    ),
    BambuLabSensorEntityDescription(
        # device.laser.power: the module's rated power, a fixed hardware value like the
        # nozzle diameter on the printers. It isn't the live output level.
        key="laser_power_rating",
        translation_key="laser_power_rating",
        icon="mdi:laser-pointer",
        native_unit_of_measurement=UnitOfPower.WATT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda self: self.coordinator.get_model().laser.laser_power,
    ),
)

LASER_BINARY_SENSORS: tuple[BambuLabBinarySensorEntityDescription, ...] = (
    BambuLabBinarySensorEntityDescription(
        key="fire_extinguisher_connected",
        translation_key="fire_extinguisher_connected",
        icon="mdi:fire-extinguisher",
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        is_on_fn=lambda self: (
            self.coordinator.get_model().laser.fire_extinguisher_connected
        ),
    ),
    BambuLabBinarySensorEntityDescription(
        # device.fire_ext.bot_err. 0 in every capture; a non-zero value has not been seen yet.
        key="fire_extinguisher_problem",
        translation_key="fire_extinguisher_problem",
        icon="mdi:fire-extinguisher",
        device_class=BinarySensorDeviceClass.PROBLEM,
        is_on_fn=lambda self: (
            self.coordinator.get_model().laser.fire_extinguisher_problem
        ),
        extra_attributes=lambda self: {
            "error_code": self.coordinator.get_model().laser.fire_extinguisher_error
        },
    ),
)

# Printer entities that also mean something on a laser. Everything else (temperatures,
# fans, AMS, layers, filament, nozzles, storage) is left out for it.
LASER_PRINTER_SENSOR_KEYS = frozenset(
    {
        "mqtt_mode",
        "wifi_signal",
        "print_status",
        "print_progress",
        "remaining_time",
        "end_time",
        "subtask_name",
        "print_type",
        "name",
        "processing_material",
        "check_in_remaining",
        "ip_address",
        "serial",
    }
)
LASER_PRINTER_BINARY_SENSOR_KEYS = frozenset(
    {"hms", "print_error", "online", "firmware_update"}
)


def _gate_for_laser(descriptions, laser_keys=frozenset()):
    """Limit printer descriptions to laser_keys on a laser. Printers are unaffected."""
    return tuple(
        replace(
            description,
            exists_fn=lambda coordinator, *args, fn=description.exists_fn, key=description.key: (
                key in laser_keys and fn(coordinator, *args)
                if _is_laser(coordinator)
                else fn(coordinator, *args)
            ),
        )
        for description in descriptions
    )


def _laser_only(descriptions):
    return tuple(replace(d, exists_fn=_is_laser) for d in descriptions)


PRINTER_SENSORS = _gate_for_laser(
    PRINTER_SENSORS, LASER_PRINTER_SENSOR_KEYS
) + _laser_only(LASER_SENSORS)
PRINTER_BINARY_SENSORS = _gate_for_laser(
    PRINTER_BINARY_SENSORS, LASER_PRINTER_BINARY_SENSOR_KEYS
) + _laser_only(LASER_BINARY_SENSORS)
VIRTUAL_TRAY_SENSORS = _gate_for_laser(VIRTUAL_TRAY_SENSORS)
VIRTUAL_TRAY_BINARY_SENSORS = _gate_for_laser(VIRTUAL_TRAY_BINARY_SENSORS)
AMS_BINARY_SENSORS = _gate_for_laser(AMS_BINARY_SENSORS)


def _ams_connected_nozzle(model, index: int) -> str | None:
    connected_nozzle = model.ams.data[index].connected_nozzle
    if connected_nozzle != "track_switch":
        return connected_nozzle
    if not model.track_switch.installed:
        return None
    return model.track_switch.ams_nozzle(index) or connected_nozzle


def _ams_uses_track_switch(model, index: int) -> bool:
    return (
        model.track_switch.installed
        and model.ams.data[index].connected_nozzle == "track_switch"
    )


AMS_SENSORS: tuple[BambuLabAMSSensorEntityDescription, ...] = (
    BambuLabAMSSensorEntityDescription(
        key="humidity_index",
        translation_key="humidity_index",
        icon="mdi:water-percent",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda self: (
            6 - self.coordinator.get_model().ams.data[self.index].humidity_index
        ),
        # We subtract from 6 to match the new Bambu Handy/Studio presentation of 1 = dry, 5 = wet while the printer sends 1 = wet, 5 = dry
    ),
    BambuLabAMSSensorEntityDescription(
        key="ams_status",
        translation_key="ams_status",
        icon="mdi:swap-horizontal",
        device_class=SensorDeviceClass.ENUM,
        options=AMS_STATUS_OPTIONS,
        value_fn=lambda self: self.coordinator.get_model().ams.data[self.index].status,
    ),
    BambuLabAMSSensorEntityDescription(
        key="humidity",
        translation_key="humidity",
        native_unit_of_measurement=PERCENTAGE,
        device_class=SensorDeviceClass.HUMIDITY,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda self: (
            self.coordinator.get_model().ams.data[self.index].humidity
        ),
        exists_fn=lambda coordinator, index: coordinator.get_model().supports_feature(
            Features.AMS_HUMIDITY
        ),
    ),
    BambuLabAMSSensorEntityDescription(
        key="temperature",
        translation_key="ams_temp",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        suggested_unit_of_measurement=UnitOfTemperature.CELSIUS,
        suggested_display_precision=0,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda self: (
            self.coordinator.get_model().ams.data[self.index].temperature
        ),
        exists_fn=lambda coordinator, index: coordinator.get_model().supports_feature(
            Features.AMS_TEMPERATURE
        ),
    ),
    BambuLabAMSSensorEntityDescription(
        key="remaining_drying_time",
        translation_key="remaining_drying_time",
        native_unit_of_measurement=UnitOfTime.MINUTES,
        suggested_unit_of_measurement=UnitOfTime.HOURS,
        suggested_display_precision=3,
        icon="mdi:fan-clock",
        device_class=SensorDeviceClass.DURATION,
        value_fn=lambda self: (
            self.coordinator.get_model().ams.data[self.index].drying_time
        ),
        exists_fn=lambda coordinator, index: (
            coordinator.get_model().supports_feature(Features.AMS_DRYING)
            and coordinator.get_model().ams.data[index].can_dry
        ),
    ),
    BambuLabAMSSensorEntityDescription(
        key="drying_blocked",
        translation_key="drying_blocked",
        icon="mdi:fan-alert",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=SensorDeviceClass.ENUM,
        options=["none", *AMS_DRYING_BLOCKED_REASONS.values(), "unknown"],
        value_fn=lambda self: (
            (self.coordinator.get_model().ams.data[self.index].drying_blocked_reasons)
            or ["none"]
        )[0],
        available_fn=lambda self: (
            self.coordinator.get_model().ams.data[self.index].drying_blocked_reasons
            is not None
        ),
        extra_attributes=lambda self: {
            "reasons": self.coordinator.get_model()
            .ams.data[self.index]
            .drying_blocked_reasons
            or []
        },
        exists_fn=lambda coordinator, index: (
            coordinator.get_model().supports_feature(Features.AMS_DRYING)
            and coordinator.get_model().ams.data[index].can_dry
        ),
    ),
    BambuLabAMSSensorEntityDescription(
        key="drying_temperature",
        translation_key="drying_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        suggested_unit_of_measurement=UnitOfTemperature.CELSIUS,
        suggested_display_precision=0,
        icon="mdi:thermometer",
        device_class=SensorDeviceClass.TEMPERATURE,
        value_fn=lambda self: (
            self.coordinator.get_model().ams.data[self.index].drying_temperature or None
        ),
        exists_fn=lambda coordinator, index: (
            coordinator.get_model().supports_feature(Features.AMS_DRYING_SETTINGS)
            and coordinator.get_model().ams.data[index].model in ["AMS 2 Pro", "AMS HT"]
        ),
    ),
    BambuLabAMSSensorEntityDescription(
        key="drying_duration",
        translation_key="drying_duration",
        native_unit_of_measurement=UnitOfTime.HOURS,
        suggested_display_precision=0,
        icon="mdi:timer-outline",
        device_class=SensorDeviceClass.DURATION,
        value_fn=lambda self: (
            self.coordinator.get_model().ams.data[self.index].drying_duration or None
        ),
        exists_fn=lambda coordinator, index: (
            coordinator.get_model().supports_feature(Features.AMS_DRYING_SETTINGS)
            and coordinator.get_model().ams.data[index].model in ["AMS 2 Pro", "AMS HT"]
        ),
    ),
    BambuLabAMSSensorEntityDescription(
        key="drying_filament",
        translation_key="drying_filament",
        icon="mdi:printer-3d-nozzle",
        value_fn=lambda self: (
            self.coordinator.get_model().ams.data[self.index].drying_filament or None
        ),
        exists_fn=lambda coordinator, index: (
            coordinator.get_model().supports_feature(Features.AMS_DRYING_SETTINGS)
            and coordinator.get_model().ams.data[index].model in ["AMS 2 Pro", "AMS HT"]
        ),
    ),
    BambuLabAMSSensorEntityDescription(
        key="connected_nozzle",
        translation_key="connected_nozzle",
        icon="mdi:printer-3d-nozzle",
        device_class=SensorDeviceClass.ENUM,
        options=list(AMS_CONNECTED_NOZZLES.values()),
        value_fn=lambda self: _ams_connected_nozzle(
            self.coordinator.get_model(), self.index
        ),
        extra_attributes=lambda self: {
            "track_switch": _ams_uses_track_switch(
                self.coordinator.get_model(), self.index
            )
        },
        exists_fn=lambda coordinator, index: coordinator.get_model().supports_feature(
            Features.DUAL_NOZZLES
        ),
    ),
)


def _ams_tray_attributes(
    model, ams_index: int, tray_index: int, display_number: int
) -> dict:
    tray = model.ams.data[ams_index].tray[tray_index]
    return {
        "slot": display_number,
        "filament_diameter": tray.filament_diameter,
        "remaining_weight_g": tray.remaining_weight_g,
        "active": tray.active,
        "bed_temp": tray.bed_temp,
        "color": f"#{tray.color}",
        "color_name": tray.color_name,
        "cols": [f"#{c}" for c in tray.cols],
        "ctype": tray.ctype,
        "dry_temp": tray.dry_temp,
        "dry_time": tray.dry_time,
        "empty": tray.empty and not tray.unassigned_spool,
        "in_extruder": model.ams.is_slot_loaded(ams_index, tray_index),
        "unknown": tray.unassigned_spool or tray.unknown,
        "state": tray.state,
        "filament_id": tray.idx,
        **({"k_value": tray.k} if model.supports_feature(Features.K_VALUE) else {}),
        "tray_weight": tray.tray_weight,
        "name": tray.display_name,
        "nozzle_temp_min": tray.nozzle_temp_min,
        "nozzle_temp_max": tray.nozzle_temp_max,
        "remain": tray.remain,
        "remain_enabled": tray.remain_enabled,
        "tag_uid": tray.tag_uid,
        "tray_uuid": tray.tray_uuid,
        "type": UNKNOWN_TRAY_LABEL
        if tray.unassigned_spool
        else _get_display_filament_type(tray.idx, tray.type),
    }


def _tray_sensor(
    tray_index: int, display_number: int
) -> BambuLabAMSSensorEntityDescription:
    return BambuLabAMSSensorEntityDescription(
        key=f"tray_{display_number}",
        translation_key="tray",
        translation_placeholders={"tray_number": str(display_number)},
        icon="mdi:printer-3d-nozzle",
        value_fn=lambda self, idx=tray_index: (
            self.coordinator.get_model().ams.data[self.index].tray[idx].display_name
        ),
        extra_attributes=lambda self: _ams_tray_attributes(
            self.coordinator.get_model(), self.index, tray_index, display_number
        ),
        exists_fn=lambda coordinator, index, idx=tray_index: (
            idx < len(coordinator.get_model().ams.data[index].tray)
        ),
    )


AMS_SENSORS: tuple[BambuLabAMSSensorEntityDescription, ...] = AMS_SENSORS + tuple(
    _tray_sensor(tray_index, tray_index + 1)
    for tray_index in range(max(RACK_AMS_SLOT_COUNT.values()))
)


# The AMS 3H and AMS 3P report measurements per zone, never as one cabinet measurement.
def _ams_zone_value(entity, zone_id, field, converter):
    value = (
        entity.coordinator.get_model()
        .ams.data[entity.index]
        .zones.get(zone_id, {})
        .get(field)
    )
    try:
        return converter(value) if value is not None else None
    except TypeError, ValueError, OverflowError:
        return None


AMS_SENSORS = tuple(
    replace(
        description,
        exists_fn=lambda coordinator, index, fn=description.exists_fn: (
            coordinator.get_model().ams.data[index].model not in RACK_AMS_SLOT_COUNT
            and fn(coordinator, index)
        ),
    )
    if description.key in ("humidity", "humidity_index", "temperature")
    else description
    for description in AMS_SENSORS
)


def _has_ams_zone(coordinator, index, zone_id):
    ams = coordinator.get_model().ams.data[index]
    # The AMS 3H always has two zones. The AMS 3P has at least one, but whether it reports a second
    # is not known yet.
    return ams.model == "AMS 3H" or (
        ams.model == "AMS 3P" and (zone_id == 0 or zone_id in ams.zones)
    )


# The zone sensors use translation keys (with the zone as a placeholder) so they are named in
# the user's language and the cards can find them without relying on entity ids. The keys stay
# zone_<n>_<field> so existing entities keep their unique ids.
for _zone in range(2):
    for _field, _translation_key, _unit, _device_class, _converter in (
        (
            "temp",
            "zone_temperature",
            UnitOfTemperature.CELSIUS,
            SensorDeviceClass.TEMPERATURE,
            float,
        ),
        ("humidity_raw", "zone_humidity", PERCENTAGE, SensorDeviceClass.HUMIDITY, int),
    ):
        AMS_SENSORS += (
            BambuLabAMSSensorEntityDescription(
                key=f"zone_{_zone + 1}_{_field}",
                translation_key=_translation_key,
                translation_placeholders={"zone_number": str(_zone + 1)},
                native_unit_of_measurement=_unit,
                suggested_display_precision=0,
                device_class=_device_class,
                value_fn=lambda self, z=_zone, f=_field, c=_converter: _ams_zone_value(
                    self, z, f, c
                ),
                exists_fn=lambda coordinator, index, z=_zone: _has_ams_zone(
                    coordinator, index, z
                ),
                extra_attributes=lambda self, z=_zone: {
                    "zone": z + 1,
                    "zone_id": z,
                    "slots": [
                        slot + 1
                        for slot in self.coordinator.get_model()
                        .ams.data[self.index]
                        .zones.get(z, {})
                        .get("zone_slots", [])
                    ],
                    "dry_setting": self.coordinator.get_model()
                    .ams.data[self.index]
                    .zones.get(z, {})
                    .get("dry_setting", {}),
                },
            ),
        )

AMS_SENSORS = _gate_for_laser(AMS_SENSORS)


HOTEND_RACK_SENSORS: tuple[BambuLabHotendRackSensorEntityDescription, ...] = (
    BambuLabHotendRackSensorEntityDescription(
        key="holder_position",
        translation_key="hotend_rack_holder_position",
        icon="mdi:robot-industrial",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=SensorDeviceClass.ENUM,
        options=["unknown", "a_top", "b_top", "centre"],
        value_fn=lambda self: {0: "unknown", 1: "a_top", 2: "b_top", 3: "centre"}.get(
            self.coordinator.get_model().hotend_rack.holder_pos, "unknown"
        ),
    ),
    BambuLabHotendRackSensorEntityDescription(
        key="holder_state",
        translation_key="hotend_rack_holder_state",
        icon="mdi:robot-industrial",
        entity_category=EntityCategory.DIAGNOSTIC,
        device_class=SensorDeviceClass.ENUM,
        options=[
            "unknown",
            "idle",
            "hotend_centre",
            "toolhead_centre",
            "calibrate_hotend_rack",
            "cut_material",
            "unlock_hotend",
            "lift_hotend_rack",
            "place_hotend",
            "pick_hotend",
            "lock_hotend",
        ],
        value_fn=lambda self: {
            -1: "unknown",
            0: "idle",
            1: "hotend_centre",
            2: "toolhead_centre",
            3: "calibrate_hotend_rack",
            4: "cut_material",
            5: "unlock_hotend",
            6: "lift_hotend_rack",
            7: "place_hotend",
            8: "pick_hotend",
            9: "lock_hotend",
        }.get(self.coordinator.get_model().hotend_rack.holder_stat, "unknown"),
    ),
)


def _hotend_sensor(
    slot_id: int, display_id: int
) -> BambuLabHotendRackSensorEntityDescription:
    return BambuLabHotendRackSensorEntityDescription(
        key=f"hotend_{slot_id}",
        translation_key="hotend_rack_hotend",
        translation_placeholders={"hotend_id": str(display_id)},
        icon="mdi:printer-3d-nozzle",
        device_class=SensorDeviceClass.ENUM,
        options=["mounted", "docked", "empty"],
        hotend_id=slot_id,
        value_fn=lambda self: (
            lambda rack, sid: (
                "mounted"
                if sid == rack.tar_id
                else "docked"
                if rack.is_slot_occupied(sid)
                else "empty"
            )
        )(self.coordinator.get_model().hotend_rack, self.entity_description.hotend_id),
        extra_attributes=lambda self: (
            lambda rack, sid, did, cf: (
                lambda has_data: {
                    "slot": did,
                    **(
                        {
                            "nozzle_type": rack.hotends[sid].type_name,
                            "nozzle_diameter": rack.hotends[sid].diameter,
                            "serial": rack.hotends[sid].serial,
                            "max_temp": rack.hotends[sid].tm,
                            "wear": rack.hotends[sid].wear,
                            "status": rack.hotends[sid].status_name,
                            "color": f"#{rack.hotends[sid].color_m}",
                            "filament_id": rack.hotends[sid].fila_id,
                            "filament_name": get_filament_name(
                                rack.hotends[sid].fila_id, cf
                            ),
                        }
                        if has_data
                        else {
                            "nozzle_type": None,
                            "nozzle_diameter": None,
                            "serial": None,
                            "max_temp": None,
                            "wear": None,
                            "status": None,
                            "color": None,
                            "filament_id": None,
                            "filament_name": None,
                        }
                    ),
                }
            )(rack.is_slot_occupied(sid) or sid == rack.tar_id)
        )(
            self.coordinator.get_model().hotend_rack,
            self.entity_description.hotend_id,
            int(self.entity_description.translation_placeholders["hotend_id"]),
            self.coordinator.client.slicer_settings.filaments,
        ),
    )


def _hotend_used_time_sensor(
    slot_id: int, display_id: int
) -> BambuLabHotendRackSensorEntityDescription:
    """Create a usage sensor for one H2C Vortek hotend slot."""
    return BambuLabHotendRackSensorEntityDescription(
        key=f"hotend_{slot_id}_used_time",
        translation_key="hotend_rack_hotend_used_time",
        translation_placeholders={"hotend_id": str(display_id)},
        icon="mdi:timer-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
        native_unit_of_measurement=UnitOfTime.HOURS,
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=1,
        hotend_id=slot_id,
        value_fn=lambda self: (
            lambda rack, sid: (
                round(rack.hotends[sid].print_time / 3600, 2)
                if rack.is_slot_occupied(sid) or sid == rack.tar_id
                else None
            )
        )(
            self.coordinator.get_model().hotend_rack,
            self.entity_description.hotend_id,
        ),
    )


HOTEND_RACK_HOTEND_SENSORS: tuple[BambuLabHotendRackSensorEntityDescription, ...] = (
    tuple(
        sensor
        for slot_id in range(16, 25)
        for sensor in (
            _hotend_sensor(slot_id, slot_id - 15),
            _hotend_used_time_sensor(slot_id, slot_id - 15),
        )
    )
)


HOTEND_RACK_SENSORS = tuple(
    replace(description, exists_fn=lambda coordinator: not _is_swaptek(coordinator))
    for description in HOTEND_RACK_SENSORS
) + tuple(
    BambuLabHotendRackSensorEntityDescription(
        key=key,
        translation_key=translation_key,
        icon="mdi:robot-industrial",
        entity_category=EntityCategory.DIAGNOSTIC,
        exists_fn=_is_swaptek,
        value_fn=lambda self, attr=attribute: getattr(
            self.coordinator.get_model().hotend_rack, attr
        ),
    )
    for key, translation_key, attribute in (
        ("holder_position", "hotend_rack_swaptek_holder_position", "holder_pos"),
        ("holder_state", "hotend_rack_swaptek_holder_state", "holder_stat"),
    )
)

HOTEND_RACK_HOTEND_SENSORS = tuple(
    replace(
        description,
        exists_fn=lambda coordinator, sid=description.hotend_id: (
            not _is_swaptek(coordinator) and sid < 22
        ),
    )
    for description in HOTEND_RACK_HOTEND_SENSORS
)

for _slot in range(16, 16 + max(SWAPTEK_TOOL_COUNT.values())):
    _number = _slot - 15
    HOTEND_RACK_HOTEND_SENSORS += (
        BambuLabHotendRackSensorEntityDescription(
            key=f"printtool_{_number}",
            translation_key="hotend_rack_printtool",
            translation_placeholders={"tool_number": str(_number)},
            hotend_id=_slot,
            device_class=SensorDeviceClass.ENUM,
            options=["mounted", "docked", "empty"],
            icon="mdi:printer-3d-nozzle",
            exists_fn=lambda coordinator, sid=_slot: _has_printtool(coordinator, sid),
            value_fn=lambda self, sid=_slot: (
                "mounted"
                if self.coordinator.get_model().hotend_rack.mounted_slot_id == sid
                else "docked"
                if self.coordinator.get_model().hotend_rack.is_slot_occupied(sid)
                else "empty"
            ),
            extra_attributes=lambda self, sid=_slot: {
                "tool": sid - 15,
                **self.coordinator.get_model().hotend_rack.filament_attributes(sid),
                "nozzle_diameter": self.coordinator.get_model()
                .hotend_rack.hotends[sid]
                .diameter,
                "nozzle_type": self.coordinator.get_model()
                .hotend_rack.hotends[sid]
                .type_name,
                "nozzle_type_code": self.coordinator.get_model()
                .hotend_rack.hotends[sid]
                .type_code,
                "max_temperature": self.coordinator.get_model()
                .hotend_rack.hotends[sid]
                .tm,
                "serial": self.coordinator.get_model().hotend_rack.hotends[sid].serial,
                "filament_id": self.coordinator.get_model()
                .hotend_rack.hotends[sid]
                .fila_id,
                "color": "#"
                + self.coordinator.get_model().hotend_rack.hotends[sid].color_m,
                "wear": self.coordinator.get_model().hotend_rack.hotends[sid].wear,
                "status_raw": self.coordinator.get_model()
                .hotend_rack.hotends[sid]
                .stat,
            },
        ),
    )
    for _suffix, _attribute, _unit, _class in (
        (
            "temperature",
            "temperature",
            UnitOfTemperature.CELSIUS,
            SensorDeviceClass.TEMPERATURE,
        ),
        (
            "target_temperature",
            "target_temperature",
            UnitOfTemperature.CELSIUS,
            SensorDeviceClass.TEMPERATURE,
        ),
        ("used_time", "print_time", UnitOfTime.HOURS, SensorDeviceClass.DURATION),
    ):
        HOTEND_RACK_HOTEND_SENSORS += (
            BambuLabHotendRackSensorEntityDescription(
                key=f"printtool_{_number}_{_suffix}",
                translation_key=f"hotend_rack_printtool_{_suffix}",
                translation_placeholders={"tool_number": str(_number)},
                hotend_id=_slot,
                native_unit_of_measurement=_unit,
                device_class=_class,
                exists_fn=lambda coordinator, sid=_slot: _has_printtool(
                    coordinator, sid
                ),
                value_fn=lambda self, sid=_slot, attr=_attribute: (
                    round(
                        self.coordinator.get_model().hotend_rack.hotends[sid].print_time
                        / 3600,
                        2,
                    )
                    if attr == "print_time"
                    else getattr(
                        self.coordinator.get_model().hotend_rack.hotends[sid], attr
                    )
                ),
            ),
        )


@dataclass
class BambuLabMakerWorldSensorEntityDescription(
    SensorEntityDescription, BambuLabSensorEntityDescriptionMixin
):
    """Sensor entity description for the account level MakerWorld stats."""

    extra_attributes: Callable[..., dict] = lambda _: {}
    # Money sensors take their unit from the account rather than the
    # description, since the wallet settles in whichever currency it was set up
    # with. Only those set this.
    unit_fn: Callable[..., str | None] | None = None


# Points and boost tokens come from the two authenticated endpoints and report
# unavailable if those fail; everything else comes from the public profile.
#
# MakerWorld splits downloads and prints between designs (the model itself) and
# instances (an individual print profile, which may sit on someone else's
# model). The profile page counts only the design half, so that is what the
# default sensors report - checked against a live profile, where a
# myDesignDownloadCount of 4200 is the "4.2 k" the page prints. The instance half
# and the combined total are available too, off by default.
MAKERWORLD_SENSORS: tuple[BambuLabMakerWorldSensorEntityDescription, ...] = (
    BambuLabMakerWorldSensorEntityDescription(
        key="makerworld_downloads",
        translation_key="makerworld_downloads",
        icon="mdi:download",
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=lambda self: self.profile.design_downloads,
    ),
    BambuLabMakerWorldSensorEntityDescription(
        key="makerworld_downloads_total",
        translation_key="makerworld_downloads_total",
        icon="mdi:download-multiple",
        state_class=SensorStateClass.TOTAL_INCREASING,
        entity_registry_enabled_default=False,
        value_fn=lambda self: self.profile.total_downloads,
    ),
    BambuLabMakerWorldSensorEntityDescription(
        key="makerworld_instance_downloads",
        translation_key="makerworld_instance_downloads",
        icon="mdi:download",
        state_class=SensorStateClass.TOTAL_INCREASING,
        entity_registry_enabled_default=False,
        value_fn=lambda self: self.profile.instance_downloads,
    ),
    BambuLabMakerWorldSensorEntityDescription(
        key="makerworld_prints",
        translation_key="makerworld_prints",
        icon="mdi:printer-3d",
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=lambda self: self.profile.design_prints,
    ),
    BambuLabMakerWorldSensorEntityDescription(
        key="makerworld_prints_total",
        translation_key="makerworld_prints_total",
        icon="mdi:printer-3d-nozzle",
        state_class=SensorStateClass.TOTAL_INCREASING,
        entity_registry_enabled_default=False,
        value_fn=lambda self: self.profile.total_prints,
    ),
    BambuLabMakerWorldSensorEntityDescription(
        key="makerworld_instance_prints",
        translation_key="makerworld_instance_prints",
        icon="mdi:printer-3d",
        state_class=SensorStateClass.TOTAL_INCREASING,
        entity_registry_enabled_default=False,
        value_fn=lambda self: self.profile.instance_prints,
    ),
    BambuLabMakerWorldSensorEntityDescription(
        key="makerworld_designs",
        translation_key="makerworld_designs",
        icon="mdi:cube-outline",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda self: self.profile.designs,
    ),
    BambuLabMakerWorldSensorEntityDescription(
        key="makerworld_likes",
        translation_key="makerworld_likes",
        icon="mdi:thumb-up",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda self: self.profile.likes,
    ),
    BambuLabMakerWorldSensorEntityDescription(
        key="makerworld_collections",
        translation_key="makerworld_collections",
        icon="mdi:bookmark-multiple",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda self: self.profile.collections,
    ),
    BambuLabMakerWorldSensorEntityDescription(
        key="makerworld_followers",
        translation_key="makerworld_followers",
        icon="mdi:account-group",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda self: self.profile.followers,
    ),
    BambuLabMakerWorldSensorEntityDescription(
        key="makerworld_following",
        translation_key="makerworld_following",
        icon="mdi:account-multiple-plus",
        state_class=SensorStateClass.MEASUREMENT,
        entity_registry_enabled_default=False,
        value_fn=lambda self: self.profile.following,
    ),
    BambuLabMakerWorldSensorEntityDescription(
        key="makerworld_points",
        translation_key="makerworld_points",
        icon="mdi:cash-multiple",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda self: self.profile.points,
    ),
    BambuLabMakerWorldSensorEntityDescription(
        key="makerworld_points_earned",
        translation_key="makerworld_points_earned",
        icon="mdi:cash-plus",
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=lambda self: self.profile.points_earned,
    ),
    BambuLabMakerWorldSensorEntityDescription(
        key="makerworld_points_spent",
        translation_key="makerworld_points_spent",
        icon="mdi:cash-minus",
        state_class=SensorStateClass.TOTAL_INCREASING,
        entity_registry_enabled_default=False,
        value_fn=lambda self: self.profile.points_spent,
    ),
    BambuLabMakerWorldSensorEntityDescription(
        key="makerworld_points_exclusive",
        translation_key="makerworld_points_exclusive",
        icon="mdi:cash-multiple",
        state_class=SensorStateClass.MEASUREMENT,
        entity_registry_enabled_default=False,
        value_fn=lambda self: self.profile.points_exclusive,
    ),
    BambuLabMakerWorldSensorEntityDescription(
        key="makerworld_boosts_received",
        translation_key="makerworld_boosts_received",
        icon="mdi:rocket-launch-outline",
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=lambda self: self.profile.boosts_received,
    ),
    BambuLabMakerWorldSensorEntityDescription(
        key="makerworld_boost_tokens",
        translation_key="makerworld_boost_tokens",
        icon="mdi:rocket-launch",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda self: self.profile.boost_tokens,
    ),
    BambuLabMakerWorldSensorEntityDescription(
        key="makerworld_boosts_used",
        translation_key="makerworld_boosts_used",
        icon="mdi:rocket",
        state_class=SensorStateClass.TOTAL_INCREASING,
        entity_registry_enabled_default=False,
        value_fn=lambda self: self.profile.boosts_used,
    ),
    BambuLabMakerWorldSensorEntityDescription(
        key="makerworld_boosts_expired",
        translation_key="makerworld_boosts_expired",
        icon="mdi:rocket-outline",
        state_class=SensorStateClass.TOTAL_INCREASING,
        entity_registry_enabled_default=False,
        value_fn=lambda self: self.profile.boosts_expired,
    ),
    # Off by default: only creators in the incentive programme ever see
    # anything but zero here, and the unit follows the account's currency.
    BambuLabMakerWorldSensorEntityDescription(
        key="makerworld_cash_redeemable",
        translation_key="makerworld_cash_redeemable",
        icon="mdi:cash-check",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        entity_registry_enabled_default=False,
        value_fn=lambda self: self.profile.cash_redeemable,
        unit_fn=lambda self: self.profile.cash_currency,
        extra_attributes=lambda self: {
            "rate_per_exclusive_point": self.profile.cash_rate_per_point,
            "minimum_payout": self.profile.cash_minimum,
            "maximum_payout": self.profile.cash_maximum,
            "review_days": self.profile.cash_review_days,
        },
    ),
    # The creator wallet, which is money rather than points. Every one of these
    # is off by default: an account outside MakerWorld's creator programmes
    # reads zero on all of them forever. They are separate entities rather than
    # attributes because each is a distinct figure someone may want to graph.
    BambuLabMakerWorldSensorEntityDescription(
        key="makerworld_wallet_balance",
        translation_key="makerworld_wallet_balance",
        icon="mdi:wallet",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        entity_registry_enabled_default=False,
        value_fn=lambda self: self.profile.wallet_balance,
        unit_fn=lambda self: self.profile.wallet_currency,
        # None of these is an account balance: they are the rules the payout
        # follows - the floor, the monthly ceiling, and what is left of it - so
        # they stay attributes of the balance they gate rather than entities.
        extra_attributes=lambda self: {
            "payout_threshold": self.profile.wallet_threshold,
            "monthly_payout_limit": self.profile.wallet_limit_monthly,
            "monthly_payout_limit_remaining": self.profile.wallet_limit_monthly_rest,
        },
    ),
    BambuLabMakerWorldSensorEntityDescription(
        key="makerworld_wallet_income",
        translation_key="makerworld_wallet_income",
        icon="mdi:cash-multiple",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        entity_registry_enabled_default=False,
        value_fn=lambda self: self.profile.wallet_total_income,
        unit_fn=lambda self: self.profile.wallet_currency,
    ),
    BambuLabMakerWorldSensorEntityDescription(
        key="makerworld_wallet_pending",
        translation_key="makerworld_wallet_pending",
        icon="mdi:cash-clock",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        entity_registry_enabled_default=False,
        value_fn=lambda self: self.profile.wallet_pending,
        unit_fn=lambda self: self.profile.wallet_currency,
    ),
    BambuLabMakerWorldSensorEntityDescription(
        key="makerworld_wallet_transferred",
        translation_key="makerworld_wallet_transferred",
        icon="mdi:bank-transfer-out",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        entity_registry_enabled_default=False,
        value_fn=lambda self: self.profile.wallet_transferred,
        unit_fn=lambda self: self.profile.wallet_currency,
    ),
    BambuLabMakerWorldSensorEntityDescription(
        key="makerworld_wallet_withdrawing",
        translation_key="makerworld_wallet_withdrawing",
        icon="mdi:cash-sync",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        entity_registry_enabled_default=False,
        value_fn=lambda self: self.profile.wallet_withdrawing,
        unit_fn=lambda self: self.profile.wallet_currency,
    ),
    # The three streams that feed the wallet, kept apart because they are
    # earned in completely different ways.
    BambuLabMakerWorldSensorEntityDescription(
        key="makerworld_commission_income",
        translation_key="makerworld_commission_income",
        icon="mdi:hand-coin",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        entity_registry_enabled_default=False,
        value_fn=lambda self: self.profile.income_commission,
        # The breakdown endpoint reports no currency of its own; the wallet it
        # pays into is the one that does.
        unit_fn=lambda self: self.profile.wallet_currency,
    ),
    BambuLabMakerWorldSensorEntityDescription(
        key="makerworld_exclusive_point_income",
        translation_key="makerworld_exclusive_point_income",
        icon="mdi:star-circle",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        entity_registry_enabled_default=False,
        value_fn=lambda self: self.profile.income_exclusive_points,
        unit_fn=lambda self: self.profile.wallet_currency,
    ),
    BambuLabMakerWorldSensorEntityDescription(
        key="makerworld_model_sales_income",
        translation_key="makerworld_model_sales_income",
        icon="mdi:cart-outline",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        entity_registry_enabled_default=False,
        value_fn=lambda self: self.profile.income_model_sales,
        unit_fn=lambda self: self.profile.wallet_currency,
        # The endpoint's own total, carried here so a mismatch with the three
        # streams is visible rather than silent.
        extra_attributes=lambda self: {
            "all_sources_total": self.profile.income_total,
        },
    ),
    BambuLabMakerWorldSensorEntityDescription(
        key="makerworld_level",
        translation_key="makerworld_level",
        icon="mdi:trophy-outline",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda self: self.profile.level,
        extra_attributes=lambda self: {
            "profile_name": self.profile.name,
            "profile_url": self.profile.profile_url,
        },
    ),
    BambuLabMakerWorldSensorEntityDescription(
        key="makerworld_badges",
        translation_key="makerworld_badges",
        icon="mdi:medal-outline",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda self: self.profile.badge_count,
        extra_attributes=lambda self: {
            "badges": list(self.profile.badges or ()),
        },
    ),
    BambuLabMakerWorldSensorEntityDescription(
        key="makerworld_featured_designs",
        translation_key="makerworld_featured_designs",
        icon="mdi:star-outline",
        state_class=SensorStateClass.MEASUREMENT,
        entity_registry_enabled_default=False,
        value_fn=lambda self: self.profile.featured_designs,
    ),
    BambuLabMakerWorldSensorEntityDescription(
        key="makerworld_contest_wins",
        translation_key="makerworld_contest_wins",
        icon="mdi:trophy-award",
        state_class=SensorStateClass.TOTAL_INCREASING,
        entity_registry_enabled_default=False,
        value_fn=lambda self: self.profile.contest_wins,
    ),
    BambuLabMakerWorldSensorEntityDescription(
        key="makerworld_creator_membership_levels",
        translation_key="makerworld_creator_membership_levels",
        icon="mdi:account-star-outline",
        state_class=SensorStateClass.MEASUREMENT,
        entity_registry_enabled_default=False,
        value_fn=lambda self: self.profile.creator_membership_levels,
    ),
    # A status number, not a measurement: no state class, and the attribute
    # carries the matching 'can subscribe' flag the profile reports next to it.
    BambuLabMakerWorldSensorEntityDescription(
        key="makerworld_commercial_license",
        translation_key="makerworld_commercial_license",
        icon="mdi:certificate-outline",
        entity_registry_enabled_default=False,
        value_fn=lambda self: self.profile.commercial_license_status,
        extra_attributes=lambda self: {
            "can_subscribe": self.profile.can_subscribe_commercial_license,
        },
    ),
)

_MQTT_SUPPORT_TYPES = {
    "PLA-S": "Sup.PLA",
    "PA-S": "Sup.PA",
    "ABS-S": "Sup.ABS",
}
_CHEMICAL_SUPPORT_TYPES = {
    "PLA": "Sup.PLA",
    "PA": "Sup.PA",
    "ABS": "Sup.ABS",
}


def _get_display_filament_type(filament_id: str | None, tray_type: str | None) -> str:
    """Map MQTT tray_type to Bambu Studio display names using FILAMENT_DATA."""
    tray_type = tray_type or ""
    if tray_type in _MQTT_SUPPORT_TYPES:
        return _MQTT_SUPPORT_TYPES[tray_type]
    if filament_id and FILAMENT_DATA.get(filament_id, {}).get("filament_is_support"):
        return _CHEMICAL_SUPPORT_TYPES.get(tray_type, tray_type)
    return tray_type


FILAMENT_INVENTORY_SENSORS: tuple[BambuLabSensorEntityDescription, ...] = (
    BambuLabSensorEntityDescription(
        key="filament_inventory",
        translation_key="filament_inventory",
        icon="mdi:database",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda self: self.coordinator.inventory.total_spool_count,
        extra_attributes=lambda self: {
            "spools": self.coordinator.inventory.spools,
        },
    ),
    BambuLabSensorEntityDescription(
        key="filament_inventory_total_remaining",
        translation_key="filament_inventory_total_remaining",
        icon="mdi:scale",
        device_class=SensorDeviceClass.WEIGHT,
        native_unit_of_measurement=UnitOfMass.GRAMS,
        suggested_unit_of_measurement=UnitOfMass.GRAMS,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda self: self.coordinator.inventory.total_remaining_g,
    ),
)
