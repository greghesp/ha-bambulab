"""The tray loaded into each extruder of a dual-nozzle printer.

`active_tray` only follows the extruder that is printing. Bambu Studio draws a
feed line for every extruder, from the slot it points at (GetSlotNow()) while its
filament sensor detects filament (HasFilamentInExt()): 0 is the right extruder
and 1 the left one.
"""

import copy
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from custom_components.bambu_lab.definitions import PRINTER_SENSORS
from custom_components.bambu_lab.pybambu.const import Printers
from custom_components.bambu_lab.pybambu.models import Device

PYBAMBU_TESTS = Path(__file__).parent / "pybambu"
MOCK_DATA = (
    Path(__file__).parents[1]
    / "custom_components"
    / "bambu_lab"
    / "pybambu"
    / "mock_data"
)

AMS_HT_INDEX = 128
RIGHT_EXTERNAL_SPOOL_INDEX = 255
SENSORS = {sensor.key: sensor for sensor in PRINTER_SENSORS}


def _entity(printer, get_version=None, status=None):
    client = MagicMock()
    client._device_type = printer
    client.slicer_settings.custom_filaments = {}
    device = Device(client)
    client._device = device
    if get_version is not None:
        device.info_update(get_version)
    if status is not None:
        device.print_update(status)
    coordinator = MagicMock()
    coordinator.client = client
    coordinator.get_model.return_value = device
    return SimpleNamespace(coordinator=coordinator)


def _x2d_payload():
    return json.loads((PYBAMBU_TESTS / "X2D.json").read_text(encoding="utf-8"))


def _x2d(status_key):
    payload = _x2d_payload()
    return _entity(Printers.X2D, payload["get_version"], payload[status_key])


def _state(entity, key):
    return SENSORS[key].value_fn(entity), SENSORS[key].extra_attributes(entity)


def test_each_extruder_reports_its_own_tray():
    # Right extruder: AMS 0 tray 3, printing. Left extruder: the AMS HT.
    entity = _x2d("push_dual_nozzle")
    ams = entity.coordinator.get_model().ams

    right, right_attributes = _state(entity, "right_extruder_tray")
    left, left_attributes = _state(entity, "left_extruder_tray")

    assert right == ams.data[0].tray[2].name
    assert (right_attributes["ams_index"], right_attributes["tray_index"]) == (0, 2)
    assert right_attributes["color"] == "#0A2989FF"
    assert left == ams.data[AMS_HT_INDEX].tray[0].name
    assert (left_attributes["ams_index"], left_attributes["tray_index"]) == (
        AMS_HT_INDEX,
        0,
    )
    assert left_attributes["color"] == "#FFFFFFFF"


@pytest.mark.parametrize(
    "status_key,printing",
    [("push_dual_nozzle", "right"), ("push_ams_ht_left", "left")],
)
def test_printing_extruder_matches_active_tray(status_key, printing):
    entity = _x2d(status_key)

    assert entity.coordinator.get_model().extruder.active_nozzle == printing
    assert _state(entity, f"{printing}_extruder_tray") == _state(entity, "active_tray")


def test_extruder_without_a_tray():
    entity = _x2d("push_ams_ht_left")

    assert _state(entity, "right_extruder_tray") == ("none", {})


def test_extruder_pointing_at_a_tray_without_filament():
    payload = _x2d_payload()
    status = copy.deepcopy(payload["push_dual_nozzle"])
    extruders = {entry["id"]: entry for entry in status["device"]["extruder"]["info"]}
    # Keep the left extruder on the AMS HT, with the `info` this printer reports
    # for an extruder that holds no filament.
    unloaded = payload["push_ams_ht_left"]["device"]["extruder"]["info"]
    extruders[1]["info"] = next(e["info"] for e in unloaded if e["id"] == 0)
    entity = _entity(Printers.X2D, payload["get_version"], status)
    ams = entity.coordinator.get_model().ams

    assert ams.extruder_ams_slot(1) == (AMS_HT_INDEX, 0)
    assert _state(entity, "left_extruder_tray") == ("none", {})
    assert _state(entity, "right_extruder_tray")[0] == ams.data[0].tray[2].name


def test_external_spool():
    payload = json.loads(
        (MOCK_DATA / "MOCK-H2DEXTSPOOLACTIVE.json").read_text(encoding="utf-8")
    )
    entity = _entity(Printers.H2D, payload["get_version"], payload["pushall"]["print"])
    spool = entity.coordinator.get_model().external_spool[0]

    right, right_attributes = _state(entity, "right_extruder_tray")

    assert right == spool.name
    assert right_attributes["ams_index"] == RIGHT_EXTERNAL_SPOOL_INDEX
    assert right_attributes["tray_index"] == 0
    assert right_attributes["type"] == "TPU"
    assert _state(entity, "left_extruder_tray") == ("none", {})


@pytest.mark.parametrize(
    "printer,fixture,exists",
    [(Printers.X2D, "X2D.json", True), (Printers.P1P, "P1P.json", False)],
)
def test_only_on_dual_nozzle_printers(printer, fixture, exists):
    payload = json.loads((PYBAMBU_TESTS / fixture).read_text(encoding="utf-8"))
    coordinator = _entity(printer, payload["get_version"]).coordinator

    for key in ("left_extruder_tray", "right_extruder_tray"):
        assert SENSORS[key].exists_fn(coordinator) is exists
