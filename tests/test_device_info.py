"""Device infos are built without the dict-style access HA 2026.12 deprecated."""

import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

pytest.importorskip("homeassistant")

from homeassistant.helpers.entity import DeviceInfo

from custom_components.bambu_lab.const import BRAND, DOMAIN
from custom_components.bambu_lab.coordinator import BambuDataUpdateCoordinator
from custom_components.bambu_lab.makerworld import MakerWorldDataUpdateCoordinator

# HA 2026.8 added via_device_id; older versions only take the via_device tuple.
HAS_VIA_DEVICE_ID = "via_device_id" in DeviceInfo.__annotations__


def _assert_no_deprecated_access(caplog):
    # HA 2026.12 logs this for every DeviceInfo key read, write or dict comparison.
    assert not [
        r for r in caplog.records if "device infos are dataclasses" in r.getMessage()
    ]


def _coordinator(printer_device):
    # A real coordinator, so the device info code runs as is, minus HA setup.
    coordinator = object.__new__(BambuDataUpdateCoordinator)
    coordinator.config_entry = SimpleNamespace(
        data={"serial": "PRINTER", "device_type": "H2D"}
    )
    coordinator.get_ha_printer_device = lambda: printer_device
    return coordinator


def _rack_device(**via):
    return DeviceInfo(
        identifiers={(DOMAIN, "PRINTER_HotendRack")},
        name="H2D_PRINTER_HotendRack",
        model="Hotend Rack",
        manufacturer=BRAND,
        hw_version="",
        sw_version="",
        **via,
    )


def test_child_device_is_linked_to_printer(caplog):
    caplog.set_level(logging.WARNING)
    coordinator = _coordinator(SimpleNamespace(id="printer-device-id"))

    device = coordinator.get_hotend_rack_device()

    if HAS_VIA_DEVICE_ID:
        assert device == _rack_device(via_device_id="printer-device-id")
    else:
        assert device == _rack_device(via_device=(DOMAIN, "PRINTER"))
    _assert_no_deprecated_access(caplog)


@pytest.mark.skipif(not HAS_VIA_DEVICE_ID, reason="needs via_device_id (HA 2026.8+)")
def test_child_device_without_registered_printer_has_no_parent(caplog):
    caplog.set_level(logging.WARNING)
    coordinator = _coordinator(None)

    device = coordinator.get_hotend_rack_device()

    assert device == _rack_device()
    _assert_no_deprecated_access(caplog)


@pytest.mark.parametrize("profile_url", ["https://makerworld.com/en/@somecreator", ""])
def test_makerworld_device_links_profile_when_known(caplog, profile_url):
    caplog.set_level(logging.WARNING)
    coordinator = MagicMock(_account_key="42")
    coordinator.data = SimpleNamespace(name="somecreator", profile_url=profile_url)

    device = MakerWorldDataUpdateCoordinator.device_info.fget(coordinator)

    expected = {"configuration_url": profile_url} if profile_url else {}
    assert device == DeviceInfo(
        identifiers={(DOMAIN, "makerworld_account_42")},
        name="MakerWorld (somecreator)",
        manufacturer="MakerWorld",
        model="Creator profile",
        **expected,
    )
    _assert_no_deprecated_access(caplog)
