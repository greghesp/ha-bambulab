from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

pytest.importorskip("homeassistant")

from custom_components.bambu_lab import (
    SLICER_SETTINGS_STARTUP_STAGGER_SECONDS as STAGGER,
)
from custom_components.bambu_lab import (
    _slicer_settings_startup_delay,
)


def _entry(entry_id, serial=None, disabled_by=None):
    data = {"serial": serial} if serial is not None else {"entry_type": "makerworld"}
    return SimpleNamespace(entry_id=entry_id, data=data, disabled_by=disabled_by)


def test_slicer_settings_delay_uses_enabled_printers_sorted_by_serial():
    entries = [
        _entry("third", "c03"),
        _entry("account"),
        _entry("disabled", "a00", disabled_by="user"),
        _entry("first", "A01"),
        _entry("second", "b02"),
    ]
    hass = MagicMock()
    hass.config_entries.async_entries.return_value = entries

    delays = {
        entry.entry_id: _slicer_settings_startup_delay(hass, entry)
        for entry in entries
        if entry.entry_id in {"first", "second", "third"}
    }

    assert delays == {"first": 0, "second": STAGGER, "third": 2 * STAGGER}
