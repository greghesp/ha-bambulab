from homeassistant.components.button import (
    ButtonEntity,
    ButtonEntityDescription,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, LOGGER
from .coordinator import BambuDataUpdateCoordinator
from .models import BambuLabEntity, HotendRackEntity
from .pybambu.commands import (
    BUZZER_SET_ALARM,
    BUZZER_SET_BEEPING,
    BUZZER_SET_SILENT,
    PAUSE,
    RESUME,
    STOP,
)
from .pybambu.const import LASER_ENGRAVERS, SWAPTEK_TOOL_COUNT, Features

PAUSE_BUTTON_DESCRIPTION = ButtonEntityDescription(
    key="pause",
    icon="mdi:pause",
    translation_key="pause",
    entity_category=EntityCategory.CONFIG,
)
RESUME_BUTTON_DESCRIPTION = ButtonEntityDescription(
    key="resume",
    icon="mdi:play",
    translation_key="resume",
    entity_category=EntityCategory.CONFIG,
)
STOP_BUTTON_DESCRIPTION = ButtonEntityDescription(
    key="stop",
    icon="mdi:stop",
    translation_key="stop",
    entity_category=EntityCategory.CONFIG,
)
RETRY_LOAD_FILAMENT_BUTTON_DESCRIPTION = ButtonEntityDescription(
    key="retry_load_filament",
    icon="mdi:reload",
    translation_key="retry_load_filament",
    entity_category=EntityCategory.CONFIG,
)
DONE_LOAD_FILAMENT_BUTTON_DESCRIPTION = ButtonEntityDescription(
    key="done_load_filament",
    icon="mdi:check",
    translation_key="done_load_filament",
    entity_category=EntityCategory.CONFIG,
)
FORCE_REFRESH_BUTTON_DESCRIPTION = ButtonEntityDescription(
    key="refresh",
    icon="mdi:refresh",
    translation_key="refresh",
    entity_category=EntityCategory.DIAGNOSTIC,
)
RACK_RAISE_BUTTON_DESCRIPTION = ButtonEntityDescription(
    key="hotend_rack_raise",
    icon="mdi:arrow-up-bold",
    translation_key="hotend_rack_raise",
    entity_category=EntityCategory.CONFIG,
)
RACK_LOWER_BUTTON_DESCRIPTION = ButtonEntityDescription(
    key="hotend_rack_lower",
    icon="mdi:arrow-down-bold",
    translation_key="hotend_rack_lower",
    entity_category=EntityCategory.CONFIG,
)

# There is no reliable way to obtain state of the buzzer, so it is better to expose as buttons
# Also, there are 3 possible states, therefore, it cannot be fully exposed by switch
BUZZER_SILENCE_BUTTON_DESCRIPTION = ButtonEntityDescription(
    key="buzzer_silence",
    icon="mdi:alarm-light-off-outline",
    translation_key="buzzer_silence",
    entity_category=EntityCategory.CONFIG,
)
BUZZER_FIRE_ALARM_BUTTON_DESCRIPTION = ButtonEntityDescription(
    key="buzzer_fire_alarm",
    icon="mdi:alarm-light",
    translation_key="buzzer_fire_alarm",
    entity_category=EntityCategory.CONFIG,
)
BUZZER_BEEPING_BUTTON_DESCRIPTION = ButtonEntityDescription(
    key="buzzer_beeping",
    icon="mdi:alarm-light-outline",
    translation_key="buzzer_beeping",
    entity_category=EntityCategory.CONFIG,
)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:

    coordinator: BambuDataUpdateCoordinator = hass.data[DOMAIN][entry.entry_id]
    if not coordinator.get_model().has_full_printer_data:
        return
    if coordinator.get_model().info.device_type in LASER_ENGRAVERS:
        # Read-only support for the R1 laser: no controls (#2552).
        return

    LOGGER.debug("BUTTON::async_setup_entry")

    # Unsure if hybrid model blocks this control.
    if not coordinator.get_model().print_fun.mqtt_signature_required:
        buttons = [
            BambuLabPauseButton(coordinator, entry),
            BambuLabResumeButton(coordinator, entry),
            BambuLabStopButton(coordinator, entry),
            BambuLabRefreshButton(coordinator, entry),
            BambuLabRetryLoadFilamentButton(coordinator, entry),
            BambuLabDoneLoadFilamentButton(coordinator, entry),
        ]

        if coordinator.get_model().supports_feature(Features.FIRE_ALARM_BUZZER):
            buttons += [
                BambuLabBuzzerSilenceButton(coordinator, entry),
                BambuLabBuzzerFireAlarmButton(coordinator, entry),
                BambuLabBuzzerBeepingButton(coordinator, entry),
            ]

        if (
            coordinator.get_model().info.device_type in SWAPTEK_TOOL_COUNT
            and coordinator.get_model().supports_feature(Features.HOTEND_RACK)
        ):
            buttons += [
                BambuLabHotendRackButton(
                    coordinator, entry, RACK_RAISE_BUTTON_DESCRIPTION, "up"
                ),
                BambuLabHotendRackButton(
                    coordinator, entry, RACK_LOWER_BUTTON_DESCRIPTION, "down"
                ),
            ]

        async_add_entities(buttons)


class BambuLabButton(BambuLabEntity, ButtonEntity):
    """Base BambuLab Button"""

    def __init__(
        self, coordinator: BambuDataUpdateCoordinator, config_entry: ConfigEntry
    ) -> None:
        """Initialise a button."""
        super().__init__(coordinator)
        self._attr_unique_id = (
            f"{config_entry.data['serial']}_{self.entity_description.key}"
        )


class BambuLabHotendRackButton(HotendRackEntity, ButtonEntity):
    """Move the Swaptek rack when printer and holder telemetry are idle."""

    def __init__(self, coordinator, config_entry, description, direction):
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{config_entry.data['serial']}_{description.key}"
        self._direction = direction

    @property
    def available(self) -> bool:
        return super().available and self.coordinator.get_model().hotend_rack.can_move

    async def async_press(self) -> None:
        if not self.available or not self.coordinator.get_model().hotend_rack.move(
            self._direction
        ):
            raise HomeAssistantError(
                "Hotend rack is not ready to move or the command could not be published"
            )
        self.coordinator.async_update_listeners()


class BambuLabPauseButton(BambuLabButton):
    """BambuLab Print Pause Button"""

    entity_description = PAUSE_BUTTON_DESCRIPTION

    @property
    def available(self) -> bool:
        """Return if the button is available"""
        if self.coordinator.data.print_job.gcode_state == "RUNNING":
            return True
        return False

    async def async_press(self) -> None:
        """Pause the Print on button press"""
        self.coordinator.client.publish(PAUSE)


class BambuLabResumeButton(BambuLabButton):
    """BambuLab Print Resume Button"""

    entity_description = RESUME_BUTTON_DESCRIPTION

    @property
    def available(self) -> bool:
        """Return if the button is available"""
        if self.coordinator.data.print_job.gcode_state == "PAUSE":
            return True
        return False

    async def async_press(self) -> None:
        """Resume the Print on button press"""
        self.coordinator.client.publish(RESUME)


class BambuLabStopButton(BambuLabButton):
    """BambuLab Print Stop Button"""

    entity_description = STOP_BUTTON_DESCRIPTION

    @property
    def available(self) -> bool:
        """Return if the button is available"""
        if (
            self.coordinator.data.print_job.gcode_state == "RUNNING"
            or self.coordinator.data.print_job.gcode_state == "PAUSE"
        ):
            return True
        return False

    async def async_press(self) -> None:
        """Stop the Print on button press"""
        self.coordinator.client.publish(STOP)


class BambuLabLoadFilamentPromptButton(BambuLabButton):
    """Answer the printer's 'observe the nozzle' prompt after an external spool load."""

    _command: dict

    @property
    def available(self) -> bool:
        """Only while the printer is waiting for the answer."""
        return self.coordinator.data.print_error.awaiting_filament_load_confirmation

    async def async_press(self) -> None:
        if not self.coordinator.client.publish(self._command):
            raise HomeAssistantError("The command could not be sent to the printer")


class BambuLabRetryLoadFilamentButton(BambuLabLoadFilamentPromptButton):
    """Retry pushing the external spool filament into the extruder."""

    entity_description = RETRY_LOAD_FILAMENT_BUTTON_DESCRIPTION

    @property
    def _command(self) -> dict:
        from .pybambu.commands import RETRY_LOAD_FILAMENT_TEMPLATE

        return RETRY_LOAD_FILAMENT_TEMPLATE


class BambuLabDoneLoadFilamentButton(BambuLabLoadFilamentPromptButton):
    """Filament has come out of the nozzle: finish the load."""

    entity_description = DONE_LOAD_FILAMENT_BUTTON_DESCRIPTION

    @property
    def _command(self) -> dict:
        from .pybambu.commands import DONE_LOAD_FILAMENT_TEMPLATE

        return DONE_LOAD_FILAMENT_TEMPLATE


class BambuLabRefreshButton(BambuLabButton):
    """BambuLab Refresh data Button"""

    entity_description = FORCE_REFRESH_BUTTON_DESCRIPTION

    @property
    def available(self) -> bool:
        return True

    async def async_press(self) -> None:
        """Force refresh MQTT info"""
        await self.coordinator.client.refresh()


class BambuLabBuzzerSilenceButton(BambuLabButton):
    """BambuLab Buzzer Silence Button"""

    entity_description = BUZZER_SILENCE_BUTTON_DESCRIPTION

    async def async_press(self) -> None:
        """Pause the Print on button press"""
        self.coordinator.client.publish(BUZZER_SET_SILENT)


class BambuLabBuzzerFireAlarmButton(BambuLabButton):
    """BambuLab Buzzer Fire Alarm Button"""

    entity_description = BUZZER_FIRE_ALARM_BUTTON_DESCRIPTION

    async def async_press(self) -> None:
        """Pause the Print on button press"""
        self.coordinator.client.publish(BUZZER_SET_ALARM)


class BambuLabBuzzerBeepingButton(BambuLabButton):
    """BambuLab Buzzer Beeping Button"""

    entity_description = BUZZER_BEEPING_BUTTON_DESCRIPTION

    async def async_press(self) -> None:
        """Pause the Print on button press"""
        self.coordinator.client.publish(BUZZER_SET_BEEPING)
