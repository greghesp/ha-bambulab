"""Optional set_filament checks: run in a Home Assistant Python environment.

The lightweight pybambu CI suite does not install Home Assistant. These tests
skip when it is absent and make no MQTT connection: the published command is
captured from a mocked client.
"""

import asyncio
import logging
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
from custom_components.bambu_lab.pybambu.const import Features

ENTITY_ID = "sensor.x1c_externalspool_external_spool"


def _publish_set_filament(
    data: dict, *, device_type: str = "X1C", spool_suffix: str = ""
) -> tuple[list, MagicMock]:
    """Fire a set_filament service event at a coordinator.

    Returns what it published and the client mock, whose AMS list records the
    default K value selection. spool_suffix picks the external spool device:
    "" for ExternalSpool, "2" for ExternalSpool2.
    """
    dual_nozzles = device_type in ("H2D", "X2D")
    printer_device = SimpleNamespace(id="printer-device")
    spool_device = SimpleNamespace(
        id="spool-device",
        via_device_id=printer_device.id,
        identifiers={(DOMAIN, f"SERIAL_ExternalSpool{spool_suffix}")},
    )
    entity_entry = SimpleNamespace(
        device_id=spool_device.id,
        unique_id=f"{device_type}_SERIAL_ExternalSpool{spool_suffix}_external_spool",
    )
    entity_reg = MagicMock()
    entity_reg.async_get.return_value = entity_entry
    device_reg = MagicMock()
    device_reg.async_get.return_value = spool_device

    coordinator = object.__new__(BambuDataUpdateCoordinator)
    coordinator._hass = MagicMock()
    coordinator.config_entry = SimpleNamespace(
        data={"serial": "SERIAL", "device_type": device_type}
    )
    coordinator.client = MagicMock()
    coordinator.client.get_device().print_fun.mqtt_signature_required = False
    coordinator.client.get_device().supports_feature.side_effect = lambda feature: (
        dual_nozzles if feature == Features.DUAL_NOZZLES else False
    )
    coordinator.get_ha_printer_device = lambda: printer_device

    async def fire():
        future = asyncio.get_running_loop().create_future()
        coordinator._hass.data = {DOMAIN: {SERVICE_CALL_FUTURES: {"call": future}}}
        event = Event(
            SERVICE_CALL_EVENT,
            {
                "service": "set_filament",
                "entity_id": ENTITY_ID,
                SERVICE_CALL_ID: "call",
                **data,
            },
        )
        await coordinator._handle_service_call_event(event)

    with (
        patch.object(
            coordinator_module.entity_registry, "async_get", return_value=entity_reg
        ),
        patch.object(
            coordinator_module.device_registry, "async_get", return_value=device_reg
        ),
    ):
        asyncio.run(fire())

    published = [call.args[0] for call in coordinator.client.publish.call_args_list]
    return published, coordinator.client


@pytest.mark.parametrize(
    ("tray_color", "expected"),
    [
        ("#ff0000", "FF0000FF"),  # '#', lower case and no alpha, all at once
        ("#FF0000FF", "FF0000FF"),  # leading '#'
        ("ff0000ff", "FF0000FF"),  # lower case
        ("FF0000", "FF0000FF"),  # RRGGBB gets an opaque alpha
        ("FF0000FF", "FF0000FF"),  # already RRGGBBAA: unchanged
        ("ff000080", "FF000080"),  # a non-opaque alpha is kept, only upper-cased
        ("FF00FF00", "FF00FF00"),  # the transparent example in docs/actions.mdx
    ],
)
def test_set_filament_publishes_normalized_color(tray_color, expected):
    published, _ = _publish_set_filament(
        {"tray_color": tray_color, "tray_type": "PLA", "tray_info_idx": "GFA00"}
    )

    assert len(published) == 1
    assert published[0]["print"]["tray_color"] == expected


def test_set_filament_without_color_publishes_empty_color():
    published, _ = _publish_set_filament({"tray_type": "PLA", "tray_info_idx": "GFA00"})

    assert len(published) == 1
    assert published[0]["print"]["tray_color"] == ""


def test_set_filament_selects_default_k_value_for_new_filament():
    published, client = _publish_set_filament(
        {"tray_color": "FF0000", "tray_type": "PLA", "tray_info_idx": "GFA00"}
    )

    assert published[0]["print"]["command"] == "ams_filament_setting"
    client.get_device().ams.select_default_k_value.assert_called_once_with(
        255, 254, "GFA00"
    )


@pytest.mark.parametrize(
    ("device_type", "spool_suffix", "expected_ams_id"),
    [
        ("X1C", "", 255),  # the only external spool
        ("X2D", "2", 255),  # ExternalSpool2 is the main spool on dual nozzle printers
        ("X2D", "", 254),  # ExternalSpool is the deputy spool on dual nozzle printers
        ("H2D", "2", 255),
        ("H2D", "", 254),
    ],
)
def test_set_filament_addresses_the_selected_external_spool(
    caplog, device_type, spool_suffix, expected_ams_id
):
    caplog.set_level(logging.WARNING)
    published, client = _publish_set_filament(
        {"tray_type": "PLA", "tray_info_idx": "GFA00"},
        device_type=device_type,
        spool_suffix=spool_suffix,
    )

    assert len(published) == 1
    command = published[0]["print"]
    assert command["ams_id"] == expected_ams_id
    # Bambu Studio sends tray_id 254 and slot_id 0 for every external spool.
    assert command["tray_id"] == 254
    assert command["slot_id"] == 0
    # The K value selection goes to the same spool.
    client.get_device().ams.select_default_k_value.assert_called_once_with(
        expected_ams_id, 254, "GFA00"
    )
    # HA 2026.12 deprecated reading DeviceInfo by key; it stops working in 2027.12.
    assert not [
        r for r in caplog.records if "device infos are dataclasses" in r.getMessage()
    ]
