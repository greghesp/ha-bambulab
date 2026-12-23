"""Printers that report a spool's remaining weight (remain_g, AMS 3H) show it on every tray sensor (#2465)."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from custom_components.bambu_lab.definitions import AMS_SENSORS, PRINTER_SENSORS
from custom_components.bambu_lab.pybambu.const import Printers
from custom_components.bambu_lab.pybambu.models import AMSTray, Device

PYBAMBU_TESTS = Path(__file__).parent / "pybambu"
SENSORS = {sensor.key: sensor for sensor in PRINTER_SENSORS}


@pytest.fixture
def client():
    client = MagicMock()
    client.slicer_settings.custom_filaments = {}
    return client


@pytest.fixture
def entity():
    return SimpleNamespace(coordinator=MagicMock(), index=0)


def _tray(client, **data):
    tray = AMSTray(client)
    tray.print_update({"id": "0", "state": 11, "tray_type": "PLA", **data})
    return tray


def test_printer_sensor_keys_are_unique():
    for model in Printers:
        # A real Device, so supports_feature() runs its real table instead of
        # returning a truthy mock for every feature.
        client = MagicMock()
        client._device_type = model
        client.slicer_settings.custom_filaments = {}
        device = Device(client)
        client._device = device
        device.info.device_type = model
        device.info.sw_ver = "01.02.00.00"
        coordinator = MagicMock()
        coordinator.get_model.return_value = device
        keys = [
            sensor.key for sensor in PRINTER_SENSORS if sensor.exists_fn(coordinator)
        ]
        assert len(keys) == len(set(keys)), f"duplicate keys on {model}"


def test_ams_tray_sensor(client, entity):
    tray = _tray(client, remain_g=612)
    entity.coordinator.get_model.return_value.ams.data = {
        0: SimpleNamespace(tray=[tray])
    }

    attributes = next(s for s in AMS_SENSORS if s.key == "tray_1").extra_attributes(
        entity
    )

    assert attributes["remaining_weight_g"] == 612


@pytest.mark.parametrize("data,expected", [({"remain_g": 612}, 612), ({}, None)])
def test_active_tray_sensor(client, entity, data, expected):
    entity.coordinator.get_model.return_value.ams.active_tray = _tray(client, **data)

    attributes = SENSORS["active_tray"].extra_attributes(entity)

    assert attributes["remaining_weight_g"] == expected


def test_extruder_tray_sensor():
    payload = json.loads((PYBAMBU_TESTS / "X2D.json").read_text(encoding="utf-8"))
    client = MagicMock()
    client._device_type = Printers.X2D
    client.slicer_settings.custom_filaments = {}
    device = Device(client)
    client._device = device
    device.info_update(payload["get_version"])
    device.print_update(payload["push_dual_nozzle"])
    # The right extruder holds AMS 0 tray 3.
    device.ams.print_update(
        {"ams": {"ams": [{"id": "0", "tray": [{"id": "2", "remain_g": 480}]}]}}
    )
    coordinator = MagicMock()
    coordinator.get_model.return_value = device
    entity = SimpleNamespace(coordinator=coordinator)

    attributes = SENSORS["right_extruder_tray"].extra_attributes(entity)

    assert attributes["remaining_weight_g"] == 480
