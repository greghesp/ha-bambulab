"""Retry / Continue buttons for the external spool load prompt (issue 1041)."""

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

pytest.importorskip("homeassistant")

from custom_components.bambu_lab.button import (
    BambuLabDoneLoadFilamentButton,
    BambuLabRetryLoadFilamentButton,
    async_setup_entry,
)
from custom_components.bambu_lab.const import DOMAIN
from custom_components.bambu_lab.pybambu.commands import (
    DONE_LOAD_FILAMENT_TEMPLATE,
    RETRY_LOAD_FILAMENT_TEMPLATE,
)
from custom_components.bambu_lab.pybambu.const import Printers


@pytest.fixture
def context():
    coordinator = MagicMock()
    coordinator.last_update_success = True
    model = coordinator.get_model()
    model.has_full_printer_data = True
    model.info.device_type = Printers.P1S
    model.print_fun.mqtt_signature_required = False
    model.supports_feature.return_value = False
    coordinator.data.print_error.awaiting_filament_load_confirmation = True
    entry = SimpleNamespace(entry_id="entry", data={"serial": "PRINTER"})
    hass = SimpleNamespace(data={DOMAIN: {"entry": coordinator}})
    return coordinator, entry, hass


def test_platform_adds_both_buttons(context):
    coordinator, entry, hass = context
    entities = []
    asyncio.run(async_setup_entry(hass, entry, entities.extend))
    ids = {entity.unique_id for entity in entities}
    assert {"PRINTER_retry_load_filament", "PRINTER_done_load_filament"} <= ids


def test_no_buttons_when_commands_need_signing(context):
    coordinator, entry, hass = context
    coordinator.get_model().print_fun.mqtt_signature_required = True
    entities = []
    asyncio.run(async_setup_entry(hass, entry, entities.extend))
    assert not entities


@pytest.mark.parametrize(
    "cls,command",
    [
        (BambuLabRetryLoadFilamentButton, RETRY_LOAD_FILAMENT_TEMPLATE),
        (BambuLabDoneLoadFilamentButton, DONE_LOAD_FILAMENT_TEMPLATE),
    ],
)
def test_press_sends_command_while_printer_waits(context, cls, command):
    coordinator, entry, _ = context
    button = cls(coordinator, entry)
    assert button.available
    asyncio.run(button.async_press())
    coordinator.client.publish.assert_called_once_with(command)


@pytest.mark.parametrize(
    "cls", [BambuLabRetryLoadFilamentButton, BambuLabDoneLoadFilamentButton]
)
def test_unavailable_when_printer_is_not_waiting(context, cls):
    coordinator, entry, _ = context
    coordinator.data.print_error.awaiting_filament_load_confirmation = False
    assert not cls(coordinator, entry).available
