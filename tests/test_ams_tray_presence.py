"""Home Assistant should distinguish an unassigned spool from an empty slot."""

from types import SimpleNamespace
from unittest.mock import MagicMock

from custom_components.bambu_lab.definitions import AMS_SENSORS
from custom_components.bambu_lab.pybambu.models import Device


def test_untagged_spool_inserted_and_removed():
    client = MagicMock()
    client.slicer_settings.custom_filaments = {}
    client.slicer_settings.filaments = {}
    device = Device(client)
    client._device = device
    entity = SimpleNamespace(coordinator=MagicMock(), index=0)
    entity.coordinator.get_model.return_value = device
    sensor = next(s for s in AMS_SENSORS if s.key == "tray_2")

    def push(units, **fields):
        device.print_update(
            {
                "command": "push_status",
                "msg": 0,
                "ams": {"ams": units, "tray_now": "255", "tray_tar": "255", **fields},
            }
        )

    # Same P1S slot and presence masks as test_ams_tray_exist_bits.py.
    tagged = {"tray_info_idx": "GFA00", "tray_type": "PLA", "tray_color": "FFFFFFFF"}
    trays = [{"id": str(i), **tagged} for i in range(4)]
    unit = {"id": "0", "humidity": "4", "temp": "25.0", "tray": trays}
    push([unit], tray_exist_bits="f")
    assert sensor.value_fn(entity) not in ("Empty", "?")

    trays[1] = {
        "id": "1",
        "tray_info_idx": "",
        "tray_type": "",
        "tray_color": "00000000",
    }
    push([unit], tray_exist_bits="f", tray_is_bbl_bits="d")
    assert sensor.value_fn(entity) == "?"
    attrs = sensor.extra_attributes(entity)
    assert attrs["name"] == attrs["type"] == "?"
    assert attrs["unknown"] is True
    assert attrs["empty"] is False

    push([], tray_exist_bits="d")
    assert sensor.value_fn(entity) == "Empty"
    attrs = sensor.extra_attributes(entity)
    assert attrs["empty"] is True
    assert attrs["unknown"] is False

    # A reported per-tray state takes precedence over the presence mask.
    trays[1] = {"id": "1", "state": 0}
    push([unit], tray_exist_bits="f")
    assert sensor.value_fn(entity) == "Empty"
