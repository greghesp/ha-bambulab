"""Issue #2355: a camera still that is refreshed on a timer while printing.

The Print snapshot image entity is off until Print snapshot interval is set above 0.
It takes a still when a print starts and then every interval, pauses while the print
is not active or the printer is offline, and keeps the last good still when a capture
fails.

Optional entity checks: run in a Home Assistant Python environment.
"""

import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytest.importorskip("homeassistant")

from homeassistant.exceptions import HomeAssistantError

from custom_components.bambu_lab import print_snapshot as snapshot_module
from custom_components.bambu_lab.const import OPTION_PRINT_SNAPSHOT_INTERVAL, Options
from custom_components.bambu_lab.coordinator import BambuDataUpdateCoordinator
from custom_components.bambu_lab.print_snapshot import (
    PrintSnapshotImage,
    PrintSnapshotIntervalNumber,
)
from custom_components.bambu_lab.pybambu.const import Features

JPEG_1 = b"\xff\xd8first"
JPEG_2 = b"\xff\xd8second"


class _Harness:
    """A snapshot entity on a stand-in hass, with the timer and camera captured."""

    def __init__(self, *, rtsp: bool = True, interval: int = 30) -> None:
        self.interval = interval
        self.coordinator = MagicMock()
        self.coordinator.last_update_success = True
        self.coordinator.get_print_snapshot_interval.side_effect = lambda: self.interval
        self.coordinator.get_option_enabled.side_effect = lambda option: (
            option == Options.CAMERA
        )
        self.model = self.coordinator.get_model()
        self.model.info.serial = "TESTSERIAL"
        self.model.info.online = True
        self.model.print_job.gcode_state = "IDLE"
        features = {Features.CAMERA_RTSP} if rtsp else {Features.CAMERA_IMAGE}
        self.model.supports_feature.side_effect = lambda feature: feature in features

        self.tasks = []
        self.hass = SimpleNamespace(async_create_background_task=self._create_task)
        self.entity = PrintSnapshotImage(MagicMock(), self.coordinator)
        self.entity.hass = self.hass
        self.entity.entity_id = "image.testserial_print_snapshot"
        self.entity.async_write_ha_state = MagicMock()

        # The timer: the callback and interval of each start, and the cancels.
        self.timers = []
        self.cancelled = 0

        self.camera_image = AsyncMock(return_value=SimpleNamespace(content=JPEG_1))
        self.registry = MagicMock()
        self.registry.async_get_entity_id.return_value = "camera.testserial_camera"

    def _create_task(self, coro, name):
        task = asyncio.get_running_loop().create_task(coro)
        self.tasks.append(task)
        return task

    def _track(self, hass, action, interval):
        self.timers.append((action, interval))

        def cancel():
            self.cancelled += 1

        return cancel

    def patches(self):
        return (
            patch.object(snapshot_module, "async_track_time_interval", self._track),
            patch.object(snapshot_module.camera, "async_get_image", self.camera_image),
            patch.object(snapshot_module.er, "async_get", return_value=self.registry),
        )

    async def update(self, **changes) -> None:
        for key, value in changes.items():
            if key == "gcode_state":
                self.model.print_job.gcode_state = value
            elif key == "online":
                self.model.info.online = value
            elif key == "interval":
                self.interval = value
        self.entity._handle_coordinator_update()
        await self.settle()

    async def tick(self) -> None:
        action, _ = self.timers[-1]
        action(datetime.now())
        await self.settle()

    async def settle(self) -> None:
        await asyncio.gather(*self.tasks)


def test_nothing_is_captured_while_the_interval_is_zero():
    async def run():
        h = _Harness(interval=0)
        p1, p2, p3 = h.patches()
        with p1, p2, p3:
            await h.update(gcode_state="RUNNING")
        assert h.timers == []
        h.camera_image.assert_not_awaited()
        assert not h.entity.available

    asyncio.run(run())


def test_nothing_is_captured_while_idle():
    async def run():
        h = _Harness()
        p1, p2, p3 = h.patches()
        with p1, p2, p3:
            await h.update(gcode_state="IDLE")
            await h.update(gcode_state="FINISH")
        assert h.timers == []
        h.camera_image.assert_not_awaited()

    asyncio.run(run())


def test_print_start_captures_at_once_then_every_interval():
    async def run():
        h = _Harness(interval=30)
        p1, p2, p3 = h.patches()
        with p1, p2, p3:
            await h.update(gcode_state="RUNNING")

            assert [interval for _, interval in h.timers] == [timedelta(seconds=30)]
            h.camera_image.assert_awaited_once()
            assert h.camera_image.await_args.args[1] == "camera.testserial_camera"
            assert h.entity.available
            assert h.entity.image() == JPEG_1
            first_time = h.entity.image_last_updated
            assert first_time is not None

            h.camera_image.return_value = SimpleNamespace(content=JPEG_2)
            await h.tick()

            assert h.entity.image() == JPEG_2
            assert h.entity.image_last_updated >= first_time
            # A plain coordinator update mid-print doesn't restart the timer.
            await h.update()
            assert len(h.timers) == 1

    asyncio.run(run())


def test_failed_capture_keeps_the_last_good_still():
    async def run():
        h = _Harness()
        p1, p2, p3 = h.patches()
        with p1, p2, p3:
            await h.update(gcode_state="RUNNING")
            taken = h.entity.image_last_updated

            h.camera_image.side_effect = HomeAssistantError("Unable to get image")
            await h.tick()

        assert h.entity.available
        assert h.entity.image() == JPEG_1
        assert h.entity.image_last_updated == taken

    asyncio.run(run())


def test_print_end_stops_captures_and_keeps_the_still():
    async def run():
        h = _Harness()
        p1, p2, p3 = h.patches()
        with p1, p2, p3:
            await h.update(gcode_state="RUNNING")
            await h.update(gcode_state="FINISH")

        assert h.cancelled == 1
        assert h.entity.available
        assert h.entity.image() == JPEG_1

    asyncio.run(run())


def test_pause_keeps_capturing():
    async def run():
        h = _Harness()
        p1, p2, p3 = h.patches()
        with p1, p2, p3:
            await h.update(gcode_state="PREPARE")
            await h.update(gcode_state="RUNNING")
            await h.update(gcode_state="PAUSE")

        assert len(h.timers) == 1
        assert h.cancelled == 0

    asyncio.run(run())


def test_offline_pauses_and_reconnect_mid_print_resumes():
    async def run():
        h = _Harness()
        p1, p2, p3 = h.patches()
        with p1, p2, p3:
            await h.update(gcode_state="RUNNING")
            await h.update(online=False)
            assert h.cancelled == 1

            h.camera_image.return_value = SimpleNamespace(content=JPEG_2)
            await h.update(online=True)

        assert len(h.timers) == 2
        assert h.camera_image.await_count == 2
        assert h.entity.image() == JPEG_2

    asyncio.run(run())


def test_changing_the_interval_restarts_the_timer_and_zero_stops_it():
    async def run():
        h = _Harness(interval=30)
        p1, p2, p3 = h.patches()
        with p1, p2, p3:
            await h.update(gcode_state="RUNNING")
            await h.update(interval=60)
            assert [interval for _, interval in h.timers] == [
                timedelta(seconds=30),
                timedelta(seconds=60),
            ]
            await h.update(interval=0)

        assert h.cancelled == 2

    asyncio.run(run())


def test_a_slow_camera_does_not_stack_captures():
    async def run():
        h = _Harness()
        release = asyncio.Event()

        async def slow(*args, **kwargs):
            await release.wait()
            return SimpleNamespace(content=JPEG_1)

        h.camera_image.side_effect = slow
        p1, p2, p3 = h.patches()
        with p1, p2, p3:
            h.model.print_job.gcode_state = "RUNNING"
            h.entity._handle_coordinator_update()
            action, _ = h.timers[-1]
            action(datetime.now())
            action(datetime.now())
            release.set()
            await h.settle()

        assert len(h.tasks) == 1
        assert h.camera_image.await_count == 1

    asyncio.run(run())


def test_chamber_camera_takes_only_new_frames():
    async def run():
        h = _Harness(rtsp=False)
        frame_time = datetime(2026, 12, 10, 12, 0, 0)
        h.model.chamber_image.get_last_update_time.side_effect = lambda: frame_time
        h.model.chamber_image.get_image.side_effect = lambda: bytearray(JPEG_1)
        p1, p2, p3 = h.patches()
        with p1, p2, p3:
            await h.update(gcode_state="RUNNING")
            assert h.entity.image() == JPEG_1
            taken = h.entity.image_last_updated

            # The chamber camera stalled: the same frame is not taken again.
            await h.tick()
            assert h.entity.image_last_updated == taken

            frame_time = frame_time + timedelta(seconds=1)
            h.model.chamber_image.get_image.side_effect = lambda: bytearray(JPEG_2)
            await h.tick()

        h.camera_image.assert_not_awaited()
        assert h.entity.image() == JPEG_2

    asyncio.run(run())


def test_chamber_camera_switched_off_takes_nothing():
    async def run():
        h = _Harness(rtsp=False)
        h.coordinator.get_option_enabled.side_effect = lambda option: False
        h.model.chamber_image.get_last_update_time.return_value = datetime(2026, 12, 10)
        p1, p2, p3 = h.patches()
        with p1, p2, p3:
            await h.update(gcode_state="RUNNING")

        assert not h.entity.available

    asyncio.run(run())


def test_rtsp_printer_without_a_camera_entity_takes_nothing():
    async def run():
        h = _Harness()
        h.registry.async_get_entity_id.return_value = None
        p1, p2, p3 = h.patches()
        with p1, p2, p3:
            await h.update(gcode_state="RUNNING")

        h.camera_image.assert_not_awaited()
        assert not h.entity.available

    asyncio.run(run())


def _coordinator_with_options(options):
    coordinator = MagicMock()
    coordinator.config_entry.options = options
    coordinator.get_print_snapshot_interval = lambda: (
        BambuDataUpdateCoordinator.get_print_snapshot_interval(coordinator)
    )
    return coordinator


@pytest.mark.parametrize(
    "options, expected",
    [
        ({}, 0),
        ({OPTION_PRINT_SNAPSHOT_INTERVAL: 30}, 30),
        ({OPTION_PRINT_SNAPSHOT_INTERVAL: "45"}, 45),
        ({OPTION_PRINT_SNAPSHOT_INTERVAL: -5}, 0),
        ({OPTION_PRINT_SNAPSHOT_INTERVAL: "junk"}, 0),
        ({OPTION_PRINT_SNAPSHOT_INTERVAL: None}, 0),
    ],
)
def test_interval_option_is_read_safely(options, expected):
    coordinator = _coordinator_with_options(options)
    assert (
        BambuDataUpdateCoordinator.get_print_snapshot_interval(coordinator) == expected
    )


def test_setting_the_interval_stores_it_and_notifies_entities():
    coordinator = _coordinator_with_options({"enable_camera": True})

    BambuDataUpdateCoordinator.set_print_snapshot_interval(coordinator, 30)

    update = coordinator._hass.config_entries.async_update_entry
    update.assert_called_once()
    assert update.call_args.kwargs["options"] == {
        "enable_camera": True,
        OPTION_PRINT_SNAPSHOT_INTERVAL: 30,
    }
    coordinator.async_update_listeners.assert_called_once()


def test_setting_the_same_interval_does_nothing():
    coordinator = _coordinator_with_options({OPTION_PRINT_SNAPSHOT_INTERVAL: 30})

    BambuDataUpdateCoordinator.set_print_snapshot_interval(coordinator, 30)

    coordinator._hass.config_entries.async_update_entry.assert_not_called()
    coordinator.async_update_listeners.assert_not_called()


def test_interval_number_reads_and_writes_the_option():
    coordinator = MagicMock()
    coordinator.get_print_snapshot_interval.return_value = 30
    number = PrintSnapshotIntervalNumber(
        coordinator, SimpleNamespace(data={"serial": "TESTSERIAL"})
    )

    assert number.unique_id == "TESTSERIAL_print_snapshot_interval"
    assert number.native_value == 30

    asyncio.run(number.async_set_native_value(44.6))

    coordinator.set_print_snapshot_interval.assert_called_once_with(45)


@pytest.mark.parametrize(
    "features, created",
    [
        ({Features.CAMERA_RTSP}, True),
        ({Features.CAMERA_IMAGE}, True),
        (set(), False),
    ],
)
def test_platforms_create_the_entities_only_for_printers_with_a_camera(
    features, created
):
    from custom_components.bambu_lab import image, number
    from custom_components.bambu_lab.const import DOMAIN

    coordinator = MagicMock()
    model = coordinator.get_model()
    model.has_full_printer_data = True
    model.info.serial = "TESTSERIAL"
    model.supports_feature.side_effect = lambda feature: feature in features
    coordinator.get_option_enabled.return_value = False
    model.ams.data = {}
    coordinator.ams_heaters = {}
    entry = SimpleNamespace(entry_id="entry", data={"serial": "TESTSERIAL"}, options={})
    hass = MagicMock()
    hass.data = {DOMAIN: {"entry": coordinator}}

    added = []
    asyncio.run(image.async_setup_entry(hass, entry, added.extend))
    asyncio.run(number.async_setup_entry(hass, entry, added.extend))

    assert any(isinstance(e, PrintSnapshotImage) for e in added) is created
    assert any(isinstance(e, PrintSnapshotIntervalNumber) for e in added) is created
