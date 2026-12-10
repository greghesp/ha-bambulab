"""Print snapshot: a camera still refreshed on a timer while printing (issue #2355).

The Print snapshot image entity is off until the Print snapshot interval number is set
above 0. While a print is active and the printer is online it takes a still when the
print starts and then at every interval. The last good still is kept when a capture
fails or the print ends, and the entity state (the image's last updated time) says
when it was taken.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime, timedelta

from homeassistant.components import camera
from homeassistant.components.image import ImageEntity
from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory, UnitOfTime
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

from .const import DOMAIN, LOGGER, Options
from .coordinator import BambuDataUpdateCoordinator
from .models import BambuLabEntity
from .pybambu.const import Features

# Print states in which the snapshot is refreshed.
PRINT_SNAPSHOT_ACTIVE_STATES = frozenset({"PREPARE", "RUNNING", "PAUSE"})
PRINT_SNAPSHOT_TIMEOUT = 15  # seconds
MAX_PRINT_SNAPSHOT_INTERVAL = 3600  # seconds


def has_print_snapshot_camera(coordinator: BambuDataUpdateCoordinator) -> bool:
    """Whether the printer has a camera the print snapshot can be taken from."""
    model = coordinator.get_model()
    return model.supports_feature(Features.CAMERA_RTSP) or model.supports_feature(
        Features.CAMERA_IMAGE
    )


class PrintSnapshotIntervalNumber(BambuLabEntity, NumberEntity):
    """Seconds between print snapshots, 0 = off. Stored in the config entry options."""

    _attr_translation_key = "print_snapshot_interval"
    _attr_icon = "mdi:camera-timer"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_mode = NumberMode.BOX
    _attr_native_min_value = 0
    _attr_native_max_value = MAX_PRINT_SNAPSHOT_INTERVAL
    _attr_native_step = 1
    _attr_native_unit_of_measurement = UnitOfTime.SECONDS

    def __init__(
        self,
        coordinator: BambuDataUpdateCoordinator,
        config_entry: ConfigEntry,
    ) -> None:
        self._attr_unique_id = f"{config_entry.data['serial']}_print_snapshot_interval"
        super().__init__(coordinator=coordinator)

    @property
    def native_value(self) -> int:
        return self.coordinator.get_print_snapshot_interval()

    async def async_set_native_value(self, value: float) -> None:
        self.coordinator.set_print_snapshot_interval(round(value))


class PrintSnapshotImage(ImageEntity, BambuLabEntity):
    """A still from the printer camera, refreshed on a timer while a print is active."""

    _attr_translation_key = "print_snapshot"
    _attr_icon = "mdi:camera-timer"

    def __init__(
        self, hass: HomeAssistant, coordinator: BambuDataUpdateCoordinator
    ) -> None:
        super().__init__(hass=hass)
        super(BambuLabEntity, self).__init__(coordinator=coordinator)
        self._attr_unique_id = f"{coordinator.get_model().info.serial}_print_snapshot"
        self._attr_content_type = "image/jpeg"
        self._image: bytes | None = None
        self._chamber_frame_time: datetime | None = None
        self._timer_interval = 0
        self._unsub_timer: Callable[[], None] | None = None
        self._capture_task: asyncio.Task | None = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self._cancel_timer)
        self._sync_schedule()

    @callback
    def _handle_coordinator_update(self) -> None:
        self._sync_schedule()
        super()._handle_coordinator_update()

    def image(self) -> bytes | None:
        return self._image

    @property
    def available(self) -> bool:
        """Available once a still was taken; the last one stays when printing stops."""
        return self._image is not None

    def _wanted_interval(self) -> int:
        """The capture interval to run now, 0 when no stills should be taken."""
        interval = self.coordinator.get_print_snapshot_interval()
        model = self.coordinator.get_model()
        if (
            interval <= 0
            or not model.info.online
            or model.print_job.gcode_state not in PRINT_SNAPSHOT_ACTIVE_STATES
        ):
            return 0
        return interval

    @callback
    def _sync_schedule(self) -> None:
        """Start, stop or change the timer to match the print and the setting."""
        interval = self._wanted_interval()
        if interval == self._timer_interval:
            return
        self._cancel_timer()
        if not interval:
            return
        self._timer_interval = interval
        self._unsub_timer = async_track_time_interval(
            self.hass, self._capture_tick, timedelta(seconds=interval)
        )
        # Take a still straight away when a print starts, or the printer comes back
        # during a print.
        self._start_capture()

    @callback
    def _cancel_timer(self) -> None:
        if self._unsub_timer is not None:
            self._unsub_timer()
            self._unsub_timer = None
        self._timer_interval = 0

    @callback
    def _capture_tick(self, _now: datetime) -> None:
        self._start_capture()

    @callback
    def _start_capture(self) -> None:
        if self._capture_task is not None and not self._capture_task.done():
            return  # The previous capture is still waiting on the camera.
        self._capture_task = self.hass.async_create_background_task(
            self._async_capture(), f"{self.entity_id} capture"
        )

    async def _async_capture(self) -> None:
        try:
            frame = await self._async_get_frame()
        except HomeAssistantError as err:
            # Keep the last good still; the next tick tries again.
            LOGGER.debug(f"Print snapshot: no still from the camera: {err}")
            return
        if not frame:
            return
        self._image = bytes(frame)
        self._attr_content_type = (
            "image/png" if self._image.startswith(b"\x89PNG") else "image/jpeg"
        )
        self._attr_image_last_updated = dt_util.utcnow()
        self.async_write_ha_state()

    async def _async_get_frame(self) -> bytes | None:
        model = self.coordinator.get_model()
        if model.supports_feature(Features.CAMERA_RTSP):
            entity_id = er.async_get(self.hass).async_get_entity_id(
                "camera", DOMAIN, f"{model.info.serial}_camera"
            )
            if entity_id is None:
                raise HomeAssistantError("the printer has no camera entity")
            image = await camera.async_get_image(
                self.hass, entity_id, timeout=PRINT_SNAPSHOT_TIMEOUT
            )
            return image.content

        if not self.coordinator.get_option_enabled(Options.CAMERA):
            raise HomeAssistantError("the camera is switched off")
        # The chamber camera keeps its latest frame. Only take a new one, so a stalled
        # camera doesn't make an old frame look fresh.
        frame_time = model.chamber_image.get_last_update_time()
        if frame_time is None or frame_time == self._chamber_frame_time:
            raise HomeAssistantError("no new frame from the chamber camera")
        self._chamber_frame_time = frame_time
        return model.chamber_image.get_image()
