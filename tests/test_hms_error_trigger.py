"""HMS error device trigger checks in a Home Assistant environment."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

pytest.importorskip("homeassistant")

from custom_components.bambu_lab.const import DOMAIN
from custom_components.bambu_lab.coordinator import BambuDataUpdateCoordinator
from custom_components.bambu_lab.pybambu.const import Printers
from custom_components.bambu_lab.pybambu.models import HMSList

HEATBED = {"attr": 50331904, "code": 65543}
FILAMENT = {"attr": 134180864, "code": 131075}


@pytest.fixture
def coordinator():
    client = MagicMock()
    client._device.info.device_type = Printers.A1
    client.user_language = "en"
    stub = MagicMock()
    stub.get_ha_printer_device.return_value = SimpleNamespace(id="device-id")
    stub.config_entry.options = {"name": "Printer"}
    stub.get_model().hms = HMSList(client)
    return stub


def _update(coordinator, errors):
    coordinator.get_model().hms.print_update({"hms": errors})
    BambuDataUpdateCoordinator._update_printer_error(coordinator)


def _fired(coordinator):
    return [call.args[1] for call in coordinator._hass.bus.async_fire.call_args_list]


def test_each_new_error_fires_its_own_event(coordinator):
    _update(coordinator, [HEATBED])
    _update(coordinator, [HEATBED, FILAMENT])

    events = _fired(coordinator)
    assert [event["code"] for event in events] == [
        "HMS_0300_0100_0001_0007",
        "HMS_07FF_7000_0002_0003",
    ]
    assert all(event["type"] == "event_printer_error" for event in events)
    assert events[1]["device_id"] == "device-id"
    assert events[1]["name"] == "Printer"
    assert events[1]["error"] and events[1]["url"]
    coordinator._hass.bus.async_fire.assert_called_with(f"{DOMAIN}_event", events[1])


def test_errors_added_together_fire_one_event_each(coordinator):
    _update(coordinator, [HEATBED, FILAMENT])

    assert [event["code"] for event in _fired(coordinator)] == [
        "HMS_0300_0100_0001_0007",
        "HMS_07FF_7000_0002_0003",
    ]


def test_removing_one_of_several_errors_fires_nothing(coordinator):
    _update(coordinator, [HEATBED, FILAMENT])
    coordinator._hass.bus.async_fire.reset_mock()

    _update(coordinator, [FILAMENT])

    coordinator._hass.bus.async_fire.assert_not_called()


def test_clearing_every_error_fires_cleared(coordinator):
    _update(coordinator, [HEATBED])
    coordinator._hass.bus.async_fire.reset_mock()

    _update(coordinator, [])

    assert [event["type"] for event in _fired(coordinator)] == ["event_printer_error_cleared"]


def test_errors_wait_for_the_device_to_be_registered(coordinator):
    coordinator.get_ha_printer_device.return_value = None
    _update(coordinator, [HEATBED])
    coordinator._hass.bus.async_fire.assert_not_called()

    coordinator.get_ha_printer_device.return_value = SimpleNamespace(id="device-id")
    BambuDataUpdateCoordinator._update_printer_error(coordinator)

    assert [event["code"] for event in _fired(coordinator)] == ["HMS_0300_0100_0001_0007"]
