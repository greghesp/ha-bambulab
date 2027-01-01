"""Print and timelapse history name the printer by its friendly name (issue #2494).

The history APIs used the printer device's registry name, which is
"<model>_<serial>", so the cards showed the serial instead of the printer's name.

Run in a Home Assistant Python environment; skips when Home Assistant is absent.
"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

pytest.importorskip("homeassistant")

from custom_components.bambu_lab import PrintHistoryAPIView, VideoAPIView
from custom_components.bambu_lab import coordinator as coordinator_module
from custom_components.bambu_lab.const import DOMAIN
from custom_components.bambu_lab.coordinator import BambuDataUpdateCoordinator

PRINT_FILE = {
    "filename": "job.3mf",
    "path": "TESTSERIAL/prints/job.3mf",
    "type": "prints",
    "size": 10,
    "size_human": "10 B",
    "modified": "2026-12-14T10:00:00",
    "thumbnail_path": None,
    "slice_info_path": None,
}
VIDEO_FILE = {
    key: value for key, value in PRINT_FILE.items() if key != "slice_info_path"
}
VIDEO_FILE.update({"filename": "job.mp4", "type": "timelapse"})

REGISTRY_DEVICE = SimpleNamespace(
    id="device-id",
    identifiers={(DOMAIN, "TESTSERIAL")},
    name="H2C_TESTSERIAL",
    name_by_user=None,
)


def _coordinator(monkeypatch, options, devices):
    monkeypatch.setattr(coordinator_module.device_registry, "async_get", MagicMock())
    monkeypatch.setattr(
        coordinator_module.device_registry,
        "async_entries_for_config_entry",
        lambda *_: devices,
    )
    coordinator = object.__new__(BambuDataUpdateCoordinator)
    coordinator._hass = coordinator.hass = MagicMock()
    coordinator.config_entry = SimpleNamespace(
        entry_id="entry",
        data={"serial": "TESTSERIAL", "device_type": "H2C"},
        options=options,
    )
    coordinator.client = MagicMock()
    coordinator.client.get_device().info.serial = "TESTSERIAL"
    coordinator.client.get_device().info.device_type = "H2C"
    coordinator.get_cached_files = AsyncMock(
        side_effect=lambda file_type: [
            dict(PRINT_FILE if file_type == "prints" else VIDEO_FILE)
        ]
    )
    return coordinator


def _get(view_class, coordinator, key):
    hass = SimpleNamespace(data={DOMAIN: {"entry": coordinator}})
    request = SimpleNamespace(query={})
    response = asyncio.run(view_class(hass).get(request))
    assert response.status == 200
    return json.loads(response.text)[key]


@pytest.mark.parametrize(
    ("view_class", "key"),
    ((PrintHistoryAPIView, "files"), (VideoAPIView, "videos")),
)
def test_history_uses_the_printer_name(monkeypatch, view_class, key):
    coordinator = _coordinator(monkeypatch, {"name": "Workshop H2C"}, [REGISTRY_DEVICE])

    [entry] = _get(view_class, coordinator, key)

    assert entry["printer_name"] == "Workshop H2C"
    assert entry["printer_serial"] == "TESTSERIAL"
    assert entry["printer_device_id"] == "device-id"


def test_history_for_an_entry_saved_without_a_name_uses_the_renamed_device(
    monkeypatch,
):
    # LAN setups made before v2.2.17 saved an empty name (issue #2429).
    renamed = SimpleNamespace(**{**vars(REGISTRY_DEVICE), "name_by_user": "Garage"})
    coordinator = _coordinator(monkeypatch, {"name": ""}, [renamed])

    [entry] = _get(PrintHistoryAPIView, coordinator, "files")

    assert entry["printer_name"] == "Garage"
