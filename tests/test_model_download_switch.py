"""Issue #2443: the "Model data loading" switch turns the printer model download off.

The switch description existed but no entity used it. It now stores the
enable_model_download option, which defaults to on.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

pytest.importorskip("homeassistant")

from custom_components.bambu_lab import switch as switch_platform
from custom_components.bambu_lab.const import DOMAIN, OPTION_NAME, Options
from custom_components.bambu_lab.coordinator import BambuDataUpdateCoordinator
from custom_components.bambu_lab.switch import BambuLabModelDownloadSwitch


def _coordinator(*, ftp_enabled=True, model_download=True):
    coordinator = MagicMock()
    coordinator.client.ftp_enabled = ftp_enabled
    coordinator.get_option_enabled.side_effect = lambda option: (
        model_download if option == Options.MODEL_DOWNLOAD else False
    )
    coordinator.set_option_enabled = AsyncMock()
    model = coordinator.get_model()
    model.has_full_printer_data = True
    model.supports_feature.return_value = False
    model.print_fun.mqtt_signature_required = True
    model.ams.data = {}
    coordinator.ams_heaters = {}
    return coordinator


def _entry():
    entry = MagicMock()
    entry.entry_id = "entry"
    entry.data = {"serial": "PRINTER"}
    return entry


def _setup(coordinator):
    entry = _entry()
    hass = MagicMock()
    hass.data = {DOMAIN: {entry.entry_id: coordinator}}
    added = []
    asyncio.run(switch_platform.async_setup_entry(hass, entry, added.extend))
    return added


def test_switch_is_created_for_lan_printers():
    added = _setup(_coordinator())

    switches = [e for e in added if isinstance(e, BambuLabModelDownloadSwitch)]
    assert len(switches) == 1
    assert switches[0].unique_id == "PRINTER_ftp"
    assert switches[0].is_on


def test_no_switch_without_a_printer_host():
    added = _setup(_coordinator(ftp_enabled=False))

    assert not any(isinstance(e, BambuLabModelDownloadSwitch) for e in added)


def test_switch_reflects_the_option():
    switch = BambuLabModelDownloadSwitch(_coordinator(model_download=False), _entry())

    assert not switch.is_on


@pytest.mark.parametrize("turn_on", [False, True])
def test_switch_stores_the_option(turn_on):
    coordinator = _coordinator(model_download=not turn_on)
    switch = BambuLabModelDownloadSwitch(coordinator, _entry())

    asyncio.run(switch.async_turn_on() if turn_on else switch.async_turn_off())

    coordinator.set_option_enabled.assert_awaited_once_with(
        Options.MODEL_DOWNLOAD, turn_on
    )
    assert switch.is_on is turn_on


def test_option_is_on_by_default_and_named_for_the_client():
    coordinator = MagicMock()
    coordinator.config_entry.options = {}

    assert BambuDataUpdateCoordinator.get_option_enabled(
        coordinator, Options.MODEL_DOWNLOAD
    )
    assert OPTION_NAME[Options.MODEL_DOWNLOAD] == "enable_model_download"


def test_changing_the_option_updates_the_client():
    coordinator = MagicMock()
    coordinator.config_entry.options = {}
    coordinator.get_option_enabled.return_value = True

    asyncio.run(
        BambuDataUpdateCoordinator.set_option_enabled(
            coordinator, Options.MODEL_DOWNLOAD, False
        )
    )

    coordinator.client.set_model_download_enabled.assert_called_once_with(False)
    options = coordinator._hass.config_entries.async_update_entry.call_args.kwargs[
        "options"
    ]
    assert options["enable_model_download"] is False
