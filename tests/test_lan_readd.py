"""Optional LAN re-add and unload checks: run in a Home Assistant Python environment.

The lightweight pybambu CI suite does not install Home Assistant, so these
tests skip when it is absent.

Adding a printer in LAN mode a second time used to create a second entry for
the same serial. Its entities collided with the first entry's unique ids, and
removing it stopped the printer's threads on the event loop, freezing Home
Assistant for several seconds (issue 892).
"""

import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

pytest.importorskip("homeassistant")

from custom_components.bambu_lab import config_flow
from custom_components.bambu_lab.config_flow import BambuLabFlowHandler
from custom_components.bambu_lab.const import DOMAIN, ENTRY_TYPE, ENTRY_TYPE_MAKERWORLD
from custom_components.bambu_lab.coordinator import BambuDataUpdateCoordinator

USER_INPUT = {
    "host": "192.168.1.50",
    "serial": "serial1",
    "access_code": "87654321",
    "enable_model_cache": True,
    "enable_timelapse_cache": True,
    "usage_hours": "0",
    "advanced": {"disable_ssl_verify": True, "enable_firmware_update": False},
}

EXISTING_OPTIONS = {
    "name": "My A1",
    "host": "192.168.1.10",
    "local_mqtt": True,
    "access_code": "12345678",
    "usage_hours": 42.0,
    "disable_ssl_verify": False,
    "force_ip": False,
}


def _entry(entry_id, domain=DOMAIN, options=None, **data):
    return SimpleNamespace(
        entry_id=entry_id, domain=domain, data=data, options=options or {}
    )


def _add_lan(monkeypatch, entries):
    """Run the LAN step for SERIAL1; returns (flow, result)."""
    client = MagicMock(try_connection=AsyncMock(return_value=0))
    client.get_device.return_value.info = SimpleNamespace(
        device_type="A1", ip_address="192.168.1.50"
    )
    monkeypatch.setattr(config_flow, "BambuClient", lambda config: client)

    flow = BambuLabFlowHandler()
    flow.hass = MagicMock()
    flow.hass.config_entries.async_entries = lambda domain: [
        entry for entry in entries if entry.domain == domain
    ]
    flow.async_create_entry = lambda **kwargs: {"type": "create_entry", **kwargs}
    flow.async_update_reload_and_abort = lambda entry, **kwargs: {
        "type": "update_reload_and_abort",
        "entry": entry,
        **kwargs,
    }

    result = asyncio.run(
        flow.async_step_Lan(dict(USER_INPUT, advanced=dict(USER_INPUT["advanced"])))
    )
    return flow, result


def test_adding_a_new_lan_printer_creates_an_entry(monkeypatch):
    other = _entry("other", serial="SERIAL2")
    makerworld = _entry("makerworld", **{ENTRY_TYPE: ENTRY_TYPE_MAKERWORLD})

    _, result = _add_lan(monkeypatch, [other, makerworld])

    assert result["type"] == "create_entry"
    assert result["data"]["serial"] == "SERIAL1"


def test_readding_a_lan_printer_updates_the_existing_entry(monkeypatch):
    existing = _entry("existing", serial="SERIAL1", options=EXISTING_OPTIONS)

    _, result = _add_lan(monkeypatch, [existing])

    assert result["type"] == "update_reload_and_abort"
    assert result["entry"] is existing
    assert result["reason"] == "already_configured_updated"
    assert result["options"] == {
        **EXISTING_OPTIONS,
        "host": "192.168.1.50",
        "local_mqtt": True,
        "access_code": "87654321",
        "disable_ssl_verify": True,
        "force_ip": False,
        "enable_timelapse_cache": False,
        "enable_download_latest_timelapse": False,
        "enable_automatic_timelapse_cleanup": False,
    }


def test_readding_ignores_entries_of_other_integrations(monkeypatch):
    foreign = _entry("foreign", domain="other_integration", serial="SERIAL1")

    _, result = _add_lan(monkeypatch, [foreign])

    assert result["type"] == "create_entry"


def test_shutdown_disconnects_off_the_event_loop():
    loop_thread = threading.get_ident()
    seen = {}

    coordinator = BambuDataUpdateCoordinator.__new__(BambuDataUpdateCoordinator)
    coordinator._shutdown = False
    coordinator._disconnected = False
    coordinator._listening_for_printer = False
    coordinator._announcement_listener = None
    coordinator._service_call_listener = MagicMock()
    coordinator.client = MagicMock()
    coordinator.client.disconnect.side_effect = lambda: seen.setdefault(
        "thread", threading.get_ident()
    )

    async def run():
        loop = asyncio.get_running_loop()
        coordinator.hass = SimpleNamespace(
            async_add_executor_job=lambda func, *args: loop.run_in_executor(
                None, func, *args
            )
        )
        # The unload stops sensor reinitialization first, which also sets _shutdown.
        coordinator._shutdown = True
        await coordinator.async_disconnect()
        # A second call (Home Assistant stopping after an unload) must be harmless.
        await coordinator.async_disconnect()

    asyncio.run(run())

    assert seen["thread"] != loop_thread
    coordinator.client.disconnect.assert_called_once()
    coordinator._service_call_listener.assert_called_once()
