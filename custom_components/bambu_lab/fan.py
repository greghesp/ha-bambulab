from collections.abc import Callable
from dataclasses import dataclass

from homeassistant.components.fan import (
    FanEntity,
    FanEntityDescription,
    FanEntityFeature,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, LOGGER
from .coordinator import BambuDataUpdateCoordinator
from .models import AirPurifierEntity, BambuLabEntity
from .pybambu.const import SWAPTEK_TOOL_COUNT, FansEnum, Features, Printers


@dataclass
class BambuLabFanEntityDescriptionMixin:
    """Mixin for required keys."""

    value_fn: Callable[..., any]


@dataclass
class BambuLabFanEntityDescription(
    FanEntityDescription, BambuLabFanEntityDescriptionMixin
):
    """Fan entity description for Bambu Lab."""

    exists_fn: Callable[..., bool] = lambda _: True
    extra_attributes: Callable[..., dict] = lambda _: {}


FANS: tuple[FanEntityDescription, ...] = (
    BambuLabFanEntityDescription(
        key="cooling_fan",
        translation_key="part_fan",
        value_fn=lambda device: device.fans.get_fan_speed(FansEnum.PART_COOLING),
    ),
    # aux = left (default)
    BambuLabFanEntityDescription(
        key="aux_fan",
        translation_key="left_aux_fan",
        value_fn=lambda device: device.fans.get_fan_speed(FansEnum.AUXILIARY),
        exists_fn=lambda coordinator: (
            coordinator.get_model().supports_feature(Features.AUX_FAN)
            and coordinator.get_model().info.device_type not in SWAPTEK_TOOL_COUNT
        ),
    ),
    # aux = right (swaptek)
    BambuLabFanEntityDescription(
        key="aux_fan",
        translation_key="right_aux_fan",
        value_fn=lambda device: device.fans.get_fan_speed(FansEnum.AUXILIARY),
        exists_fn=lambda coordinator: (
            coordinator.get_model().supports_feature(Features.AUX_FAN)
            and coordinator.get_model().info.device_type in SWAPTEK_TOOL_COUNT
        ),
    ),
    # secondary = right (default)
    BambuLabFanEntityDescription(
        key="secondary_aux_fan",
        translation_key="right_aux_fan",
        value_fn=lambda device: device.fans.get_fan_speed(FansEnum.SECONDARY_AUXILIARY),
        exists_fn=lambda coordinator: (
            coordinator.get_model().supports_feature(Features.SECONDARY_AUX_FAN)
            and coordinator.get_model().info.device_type not in SWAPTEK_TOOL_COUNT
        ),
    ),
    # secondary = left (swaptek)
    BambuLabFanEntityDescription(
        key="secondary_aux_fan",
        translation_key="left_aux_fan",
        value_fn=lambda device: device.fans.get_fan_speed(FansEnum.SECONDARY_AUXILIARY),
        exists_fn=lambda coordinator: (
            coordinator.get_model().supports_feature(Features.SECONDARY_AUX_FAN)
            and coordinator.get_model().info.device_type in SWAPTEK_TOOL_COUNT
        ),
    ),
    # Exhaust fan (FansEnum.CHAMBER) on every printer
    BambuLabFanEntityDescription(
        key="chamber_fan",
        translation_key="exhaust_fan",
        value_fn=lambda device: device.fans.get_fan_speed(FansEnum.CHAMBER),
        exists_fn=lambda coordinator: (
            coordinator.get_model().info.device_type in SWAPTEK_TOOL_COUNT
            or coordinator.get_model().supports_feature(Features.CHAMBER_FAN)
        ),
    ),
    # H3C's separate chamber fan
    BambuLabFanEntityDescription(
        key="h3c_chamber_fan",
        translation_key="chamber_fan",
        value_fn=lambda device: device.fans.get_fan_speed(FansEnum.AMS3H_CHAMBER),
        exists_fn=lambda coordinator: (
            coordinator.get_model().info.device_type == Printers.H3C
        ),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:

    coordinator: BambuDataUpdateCoordinator = hass.data[DOMAIN][entry.entry_id]
    if not coordinator.get_model().has_full_printer_data:
        return

    LOGGER.debug("FAN::async_setup_entry")
    if coordinator.get_model().air_purifier.ready:
        async_add_entities([BambuLabAirPurifierFan(coordinator)])
    # Fans work in hybrid mode so we don't need to block entities on that.
    if not coordinator.get_model().print_fun.mqtt_signature_required:
        for description in FANS:
            if description.exists_fn(coordinator):
                async_add_entities([BambuLabFan(coordinator, description, entry)])

    LOGGER.debug("FAN::async_setup_entry DONE")


class BambuLabFan(BambuLabEntity, FanEntity):
    """Defined the Fan"""

    def __init__(
        self,
        coordinator: BambuDataUpdateCoordinator,
        description: BambuLabFanEntityDescription,
        config_entry: ConfigEntry,
    ) -> None:
        """Initialize the fan."""
        self.entity_description = description
        printer_type = coordinator.get_model().info.device_type
        key = description.key
        self._attr_unique_id = f"{config_entry.data['serial']}_{key}"
        self._attr_supported_features = (
            FanEntityFeature.SET_SPEED
            | FanEntityFeature.TURN_ON
            | FanEntityFeature.TURN_OFF
        )

        super().__init__(coordinator=coordinator)

    @property
    def is_on(self) -> bool | None:
        """Return the state of the fan"""
        speed = self.entity_description.value_fn(self.coordinator.get_model())
        return speed > 0 if speed is not None else None

    @property
    def percentage(self) -> int | None:
        """Return the current speed percentage."""
        return self.entity_description.value_fn(self.coordinator.get_model())

    def _set_percentage(self, percentage: int) -> None:
        """Set the speed percentage of the fan."""
        fan = {
            "cooling_fan": FansEnum.PART_COOLING,
            "aux_fan": FansEnum.AUXILIARY,
            "chamber_fan": FansEnum.CHAMBER,
            "secondary_aux_fan": FansEnum.SECONDARY_AUXILIARY,
            "exhaust_fan": FansEnum.CHAMBER,
            "h3c_chamber_fan": FansEnum.AMS3H_CHAMBER,
        }[self.entity_description.key]
        if (
            fan == FansEnum.AMS3H_CHAMBER
            and not self.coordinator.get_model().fans.h3c_chamber_fan_controllable
        ):
            raise HomeAssistantError(
                "Chamber fan is not controllable in the current airduct mode"
            )
        # Turning it off stays allowed so automations that switch every fan off keep working.
        if (
            fan == FansEnum.SECONDARY_AUXILIARY
            and percentage > 0
            and self.coordinator.get_model().fans.secondary_aux_fan_locked_off
        ):
            raise HomeAssistantError(
                "The printer keeps this fan off in the current airduct mode"
            )
        if not self.coordinator.get_model().fans.set_fan_speed(fan, percentage):
            raise HomeAssistantError("Fan command could not be published")

    def set_percentage(self, percentage: int) -> None:
        """Set the speed percentage of the fan."""
        self._set_percentage(percentage)

    def turn_on(
        self,
        speed: str = None,
        percentage: int = None,
        preset_mode: str = None,
        **kwargs: any,
    ) -> None:
        """Turn the fan on."""
        self._set_percentage(100 if percentage is None else percentage)

    def turn_off(self, **kwargs) -> None:
        """Turn the fan off."""
        self._set_percentage(0)


class BambuLabAirPurifierFan(AirPurifierEntity, FanEntity):
    """Control the E1's discrete modes without assuming command success."""

    _attr_translation_key = "air_purifier"
    _attr_icon = "mdi:air-purifier"
    _attr_preset_modes = ["auto", "silent", "standard", "max"]
    _mode_by_gear = {0: "off", 1: "silent", 2: "standard", 3: "max", 15: "auto"}

    def __init__(self, coordinator):
        super().__init__(coordinator)
        self._attr_unique_id = f"{self._purifier_serial}_air_purifier"

    @property
    def supported_features(self) -> FanEntityFeature:
        if self.coordinator.get_model().print_fun.mqtt_signature_required:
            return FanEntityFeature(0)
        return (
            FanEntityFeature.PRESET_MODE
            | FanEntityFeature.TURN_ON
            | FanEntityFeature.TURN_OFF
        )

    @property
    def is_on(self) -> bool | None:
        gear = self.coordinator.get_model().air_purifier.gear
        return gear != 0 if gear in self._mode_by_gear else None

    @property
    def preset_mode(self) -> str | None:
        mode = self._mode_by_gear.get(self.coordinator.get_model().air_purifier.gear)
        return mode if mode != "off" else None

    @property
    def extra_state_attributes(self) -> dict:
        purifier = self.coordinator.get_model().air_purifier
        return {
            "filter_type_raw": purifier.filter_type,
            "filter_used_raw": purifier.filter_used_raw,
            "filter_total_raw": purifier.filter_total_raw,
        }

    def _set_mode(self, mode: str) -> None:
        if self.coordinator.get_model().print_fun.mqtt_signature_required:
            raise HomeAssistantError(
                "Air purifier control requires unsigned MQTT commands"
            )
        if not self.available or not self.coordinator.get_model().air_purifier.set_mode(
            mode
        ):
            raise HomeAssistantError("Air purifier command could not be published")

    def set_preset_mode(self, preset_mode: str) -> None:
        if preset_mode not in self._attr_preset_modes:
            raise HomeAssistantError(f"Unsupported air purifier mode: {preset_mode}")
        self._set_mode(preset_mode)

    def turn_on(
        self, percentage: int | None = None, preset_mode: str | None = None, **kwargs
    ) -> None:
        if percentage is not None:
            raise HomeAssistantError(
                "Air purifier does not support percentage-based speed control"
            )
        if preset_mode is not None:
            self.set_preset_mode(preset_mode)
        else:
            self._set_mode("auto")

    def turn_off(self, **kwargs) -> None:
        self._set_mode("off")
