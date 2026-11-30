"""Optional set_filament checks: run in a Home Assistant Python environment.

The lightweight pybambu CI suite does not install Home Assistant. These tests
skip when it is absent and make no MQTT connection: the published command is
captured from a mocked client.
"""
import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

pytest.importorskip("homeassistant")

from homeassistant.core import Event
from custom_components.bambu_lab import coordinator as coordinator_module
from custom_components.bambu_lab.const import (
    DOMAIN,
    SERVICE_CALL_EVENT,
    SERVICE_CALL_FUTURES,
    SERVICE_CALL_ID,
)
from custom_components.bambu_lab.coordinator import BambuDataUpdateCoordinator

ENTITY_ID = "sensor.x1c_externalspool_external_spool"


def _publish_set_filament(data: dict, nozzle_diameter=0.4) -> list:
    """Fire a set_filament service event at a coordinator and return what it published."""
    printer_device = SimpleNamespace(id="printer-device")
    spool_device = SimpleNamespace(id="spool-device", via_device_id=printer_device.id)
    entity_entry = SimpleNamespace(
        device_id=spool_device.id,
        unique_id="X1C_SERIAL_ExternalSpool_external_spool",
    )
    entity_reg = MagicMock()
    entity_reg.async_get.return_value = entity_entry
    device_reg = MagicMock()
    device_reg.async_get.return_value = spool_device

    coordinator = object.__new__(BambuDataUpdateCoordinator)
    coordinator._hass = MagicMock()
    coordinator.client = MagicMock()
    coordinator.client.get_device().print_fun.mqtt_signature_required = False
    coordinator.client.get_device().info.active_nozzle_diameter = nozzle_diameter
    coordinator.get_ha_printer_device = lambda: printer_device

    async def fire():
        future = asyncio.get_running_loop().create_future()
        coordinator._hass.data = {DOMAIN: {SERVICE_CALL_FUTURES: {"call": future}}}
        event = Event(
            SERVICE_CALL_EVENT,
            {"service": "set_filament", "entity_id": ENTITY_ID, SERVICE_CALL_ID: "call", **data},
        )
        await coordinator._handle_service_call_event(event)

    with patch.object(coordinator_module.entity_registry, "async_get", return_value=entity_reg), \
         patch.object(coordinator_module.device_registry, "async_get", return_value=device_reg):
        asyncio.run(fire())

    return [call.args[0] for call in coordinator.client.publish.call_args_list]


@pytest.mark.parametrize(
    ("tray_color", "expected"),
    [
        ("#ff0000", "FF0000FF"),    # '#', lower case and no alpha, all at once
        ("#FF0000FF", "FF0000FF"),  # leading '#'
        ("ff0000ff", "FF0000FF"),   # lower case
        ("FF0000", "FF0000FF"),     # RRGGBB gets an opaque alpha
        ("FF0000FF", "FF0000FF"),   # already RRGGBBAA: unchanged
        ("ff000080", "FF000080"),   # a non-opaque alpha is kept, only upper-cased
        ("FF00FF00", "FF00FF00"),   # the transparent example in docs/actions.mdx
    ],
)
def test_set_filament_publishes_normalized_color(tray_color, expected):
    published = _publish_set_filament({"tray_color": tray_color, "tray_type": "PLA", "tray_info_idx": "GFA00"})

    assert len(published) == 2
    assert published[0]["print"]["tray_color"] == expected


def test_set_filament_without_color_publishes_empty_color():
    published = _publish_set_filament({"tray_type": "PLA", "tray_info_idx": "GFA00"})

    assert len(published) == 2
    assert published[0]["print"]["tray_color"] == ""


def test_set_filament_selects_default_k_value_for_new_filament():
    published = _publish_set_filament(
        {"tray_color": "FF0000", "tray_type": "PLA", "tray_info_idx": "GFA00"}
    )

    assert published[0]["print"]["command"] == "ams_filament_setting"
    assert published[1] == {
        "print": {
            "sequence_id": "0",
            "command": "extrusion_cali_sel",
            "tray_id": 254,
            "ams_id": 255,
            "slot_id": 0,
            "cali_idx": -1,
            "filament_id": "GFA00",
            "nozzle_diameter": "0.4",
        }
    }


@pytest.mark.parametrize(
    ("nozzle_diameter", "expected"),
    [(0.6, "0.6"), (0.2, "0.2"), (None, "0.4")],
)
def test_default_k_value_uses_installed_nozzle_diameter(nozzle_diameter, expected):
    published = _publish_set_filament(
        {"tray_color": "FF0000", "tray_type": "PETG", "tray_info_idx": "GFG99"},
        nozzle_diameter=nozzle_diameter,
    )

    assert published[1]["print"]["nozzle_diameter"] == expected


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
def test_default_k_value_command_tray_ids(ams_index, tray_index, expected_tray_id):
    coordinator = object.__new__(BambuDataUpdateCoordinator)
    coordinator.client = MagicMock()
    coordinator.client.get_device().info.active_nozzle_diameter = 0.4

    command = coordinator._default_k_value_command(ams_index, tray_index, "GFL99")[
        "print"
    ]

    assert command["ams_id"] == ams_index
    assert command["slot_id"] == tray_index
    assert command["tray_id"] == expected_tray_id
    assert command["cali_idx"] == -1
    assert command["filament_id"] == "GFL99"
