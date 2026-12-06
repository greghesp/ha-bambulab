"""The `in_extruder` attribute of trays and external spools (#2428)."""

import copy
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from custom_components.bambu_lab.definitions import (
    AMS_SENSORS,
    VIRTUAL_TRAY_SENSORS,
)
from custom_components.bambu_lab.pybambu.const import Printers
from custom_components.bambu_lab.pybambu.models import Device

FIXTURE = Path(__file__).parent / "pybambu" / "X2D.json"

AMS_HT_INDEX = 128
# extruder.info[].snow is unit << 8 | tray.
RIGHT_EXTERNAL_SPOOL = 0xFF00
LEFT_EXTERNAL_SPOOL = 0xFE00


def _sensor(sensors, key):
    return next(sensor for sensor in sensors if sensor.key == key)


@pytest.fixture
def payload():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


@pytest.fixture
def coordinator(payload):
    client = MagicMock()
    client._device_type = Printers.X2D
    client.slicer_settings.custom_filaments = {}
    client.ftp_enabled = False
    device = Device(client)
    client._device = device
    device.info_update(payload["get_version"])
    coordinator = MagicMock()
    coordinator.client = client
    coordinator.get_model.return_value = device
    return coordinator


def _entity(coordinator, index):
    return SimpleNamespace(coordinator=coordinator, index=index)


def _in_extruder(coordinator, spool_index):
    sensor = _sensor(VIRTUAL_TRAY_SENSORS, "external_spool")
    return sensor.extra_attributes(_entity(coordinator, spool_index))["in_extruder"]


def test_ams_tray_attribute(coordinator, payload):
    # Right extruder: AMS 0 tray 3, printing. Left extruder: the AMS HT.
    coordinator.get_model().print_update(payload["push_dual_nozzle"])

    def tray(ams_index, key):
        return _sensor(AMS_SENSORS, key).extra_attributes(
            _entity(coordinator, ams_index)
        )

    assert tray(0, "tray_3")["in_extruder"] is True
    assert tray(0, "tray_3")["active"] is True
    assert tray(AMS_HT_INDEX, "tray_1")["in_extruder"] is True
    assert tray(AMS_HT_INDEX, "tray_1")["active"] is False
    assert tray(0, "tray_1")["in_extruder"] is False


def test_external_spool_attribute(coordinator, payload):
    data = copy.deepcopy(payload["push_dual_nozzle"])
    coordinator.get_model().print_update(data)

    assert _in_extruder(coordinator, 0) is False
    assert _in_extruder(coordinator, 1) is False

    # Both filament sensors are on in this capture, feed the left extruder from its spool.
    extruders = {entry["id"]: entry for entry in data["device"]["extruder"]["info"]}
    extruders[1]["snow"] = LEFT_EXTERNAL_SPOOL
    coordinator.get_model().print_update(data)

    assert _in_extruder(coordinator, 0) is False
    assert _in_extruder(coordinator, 1) is True

    extruders[0]["snow"] = RIGHT_EXTERNAL_SPOOL
    coordinator.get_model().print_update(data)

    assert _in_extruder(coordinator, 0) is True
    assert _in_extruder(coordinator, 1) is True
