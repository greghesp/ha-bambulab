"""AMSList.select_default_k_value builds the command Bambu Studio sends after a filament change (#2055)."""

from unittest.mock import MagicMock

import pytest
from pybambu.models import AMSList


def _select(ams_index, tray_index, filament_id="GFL99", nozzle_diameter=0.4) -> dict:
    client = MagicMock()
    client._device.info.active_nozzle_diameter = nozzle_diameter
    AMSList(client).select_default_k_value(ams_index, tray_index, filament_id)
    client.publish.assert_called_once()
    return client.publish.call_args.args[0]


def test_external_spool_command():
    assert _select(255, 254, "GFA00") == {
        "print": {
            "sequence_id": "0",
            "command": "extrusion_cali_sel",
            "tray_id": 255,
            "ams_id": 255,
            "slot_id": 0,
            "cali_idx": -1,
            "filament_id": "GFA00",
            "nozzle_diameter": "0.4",
        }
    }


@pytest.mark.parametrize(
    "ams_index",
    [
        255,  # main external spool, the only one on single nozzle printers
        254,  # deputy external spool on dual nozzle printers
    ],
)
def test_external_spools_use_their_own_id(ams_index):
    # Bambu Studio's get_tray_id_by_ams_id_and_slot_id: a virtual slot's tray id is its
    # ams id, and slot_id is 0. ams_filament_setting's hardcoded tray_id 254 does not apply.
    command = _select(ams_index, 254)["print"]

    assert command["ams_id"] == ams_index
    assert command["tray_id"] == ams_index
    assert command["slot_id"] == 0


@pytest.mark.parametrize(
    ("ams_index", "tray_index", "expected_tray_id"),
    [
        (0, 0, 0),  # first AMS, first slot
        (0, 3, 3),
        (1, 2, 6),  # second AMS: ams_id * 4 + slot
        (3, 3, 15),
        (128, 0, 128),  # AMS HT: Studio uses the AMS id
        (129, 0, 129),
    ],
)
def test_tray_ids(ams_index, tray_index, expected_tray_id):
    command = _select(ams_index, tray_index)["print"]

    assert command["ams_id"] == ams_index
    assert command["slot_id"] == tray_index
    assert command["tray_id"] == expected_tray_id
    assert command["cali_idx"] == -1
    assert command["filament_id"] == "GFL99"


@pytest.mark.parametrize(
    ("nozzle_diameter", "expected"),
    [(0.6, "0.6"), (0.2, "0.2"), (None, "0.4")],
)
def test_uses_installed_nozzle_diameter(nozzle_diameter, expected):
    assert (
        _select(0, 0, nozzle_diameter=nozzle_diameter)["print"]["nozzle_diameter"]
        == expected
    )


def test_does_not_change_the_template():
    from pybambu.commands import EXTRUSION_CALI_SEL_TEMPLATE

    _select(1, 2, "GFG99", 0.6)

    assert EXTRUSION_CALI_SEL_TEMPLATE["print"]["filament_id"] == ""
    assert EXTRUSION_CALI_SEL_TEMPLATE["print"]["tray_id"] == 0
