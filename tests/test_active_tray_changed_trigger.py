"""Active tray changed device trigger checks in a Home Assistant environment."""

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

pytest.importorskip("homeassistant")

from custom_components.bambu_lab.const import DOMAIN
from custom_components.bambu_lab.coordinator import BambuDataUpdateCoordinator
from custom_components.bambu_lab.device_trigger import (
    TRIGGER_SCHEMA,
    async_get_triggers,
)

EVENT = "event_active_tray_changed"


@pytest.fixture
def coordinator():
    # Run the real event handling methods on a stub so no printer connection is needed.
    stub = MagicMock()
    stub._shutdown = False
    stub.get_ha_printer_device.return_value = SimpleNamespace(id="device-id")
    stub.config_entry.options = {"name": "Printer"}
    model = stub.get_model()
    model.last_active_tray_change = ((0, 0), (1, 2))
    model.ams.active_tray = SimpleNamespace(name="PLA Basic")
    for name in ("PublishDeviceTriggerEvent", "_publish_active_tray_changed"):
        method = getattr(BambuDataUpdateCoordinator, name)
        setattr(
            stub,
            name,
            lambda *args, _method=method, **kwargs: _method(stub, *args, **kwargs),
        )
    return stub


def test_trigger_is_offered_and_valid():
    triggers = asyncio.run(async_get_triggers(MagicMock(), "device-id"))
    trigger = next(t for t in triggers if t["type"] == EVENT)
    TRIGGER_SCHEMA({k: v for k, v in trigger.items() if k != "metadata"})


def test_event_carries_both_trays_and_the_filament(coordinator):
    BambuDataUpdateCoordinator.event_handler_internal(coordinator, EVENT)
    coordinator._hass.bus.async_fire.assert_called_once_with(
        f"{DOMAIN}_event",
        {
            "device_id": "device-id",
            "name": "Printer",
            "type": EVENT,
            "ams_index": 1,
            "tray_index": 2,
            "previous_ams_index": 0,
            "previous_tray_index": 0,
            "filament": "PLA Basic",
        },
    )


def test_filament_is_none_after_an_unload(coordinator):
    coordinator.get_model().last_active_tray_change = ((1, 2), (255, 255))
    coordinator.get_model().ams.active_tray = None
    BambuDataUpdateCoordinator.event_handler_internal(coordinator, EVENT)
    data = coordinator._hass.bus.async_fire.call_args.args[1]
    assert (data["ams_index"], data["tray_index"], data["filament"]) == (255, 255, None)


def test_event_is_skipped_before_device_is_registered(coordinator):
    coordinator.get_ha_printer_device.return_value = None
    BambuDataUpdateCoordinator.event_handler_internal(coordinator, EVENT)
    coordinator._hass.bus.async_fire.assert_not_called()
