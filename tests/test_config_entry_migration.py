"""v2 -> v3 fan unique_id migration. Optional entity checks, they need HA."""

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

pytest.importorskip("homeassistant")

from custom_components.bambu_lab import (
    _SWAPTEK_LEGACY_TO_CANONICAL,
    async_migrate_entry,
)
from custom_components.bambu_lab.pybambu.const import Printers

PRINTER_DATA = {"device_type": Printers.P3C, "serial": "TESTSERIAL"}
MAKERWORLD_DATA = {"entry_type": "makerworld", "email": "someone@example.com"}
INVENTORY_DATA = {"entry_type": "filament_inventory", "email": "someone@example.com"}


def make_hass(existing_canonical=()):
    """A hass double whose entity registry has no entries beyond those given."""
    registry = MagicMock()
    registry.async_get_entity_id.side_effect = lambda domain, platform, uid: (
        "sensor.duplicate" if uid in existing_canonical else None
    )
    hass = SimpleNamespace(
        config_entries=SimpleNamespace(async_update_entry=MagicMock())
    )
    return hass, registry


def migrate(hass, data, version=2, entry_id="TESTENTRY"):
    entry = SimpleNamespace(version=version, data=data, entry_id=entry_id)
    assert asyncio.run(async_migrate_entry(hass, entry)) is True


def legacy_registry_entry(old_key):
    return SimpleNamespace(
        domain="sensor",
        platform="bambu_lab",
        unique_id=f"TESTSERIAL_{old_key}",
        entity_id=f"sensor.{old_key}",
    )


def updated_versions(hass):
    return [
        call.kwargs["version"]
        for call in hass.config_entries.async_update_entry.call_args_list
    ]


def test_swaptek_legacy_ids_become_canonical():
    hass, registry = make_hass()
    calls = []

    async def run_migrate(hass, entry_id, callback):
        calls.append(entry_id)
        for old, new in _SWAPTEK_LEGACY_TO_CANONICAL.items():
            assert callback(legacy_registry_entry(old)) == {
                "new_unique_id": f"TESTSERIAL_{new}"
            }
        # Anything not on the map stays put.
        assert callback(legacy_registry_entry("filter_state")) is None

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("custom_components.bambu_lab.er.async_get", lambda hass: registry)
        mp.setattr("custom_components.bambu_lab.er.async_migrate_entries", run_migrate)
        migrate(hass, dict(PRINTER_DATA))

    assert calls, "the entity registry migration never ran"
    assert updated_versions(hass) == [3]
    registry.async_remove.assert_not_called()


def test_canonical_entry_alongside_legacy_drops_the_stale_one():
    # part_fan maps to cooling_fan; the registry already has cooling_fan.
    hass, registry = make_hass(existing_canonical={"TESTSERIAL_cooling_fan"})

    async def run_migrate(hass, entry_id, callback):
        entry = legacy_registry_entry("part_fan")
        assert callback(entry) is None

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("custom_components.bambu_lab.er.async_get", lambda hass: registry)
        mp.setattr("custom_components.bambu_lab.er.async_migrate_entries", run_migrate)
        migrate(hass, dict(PRINTER_DATA))

    registry.async_remove.assert_called_once_with("sensor.part_fan")
    assert updated_versions(hass) == [3]


def test_non_swaptek_printer_skips_the_entity_registry():
    hass, registry = make_hass()

    async def fail_migrate(hass, entry_id, callback):
        raise AssertionError("the entity registry must not be touched")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("custom_components.bambu_lab.er.async_get", lambda hass: registry)
        mp.setattr("custom_components.bambu_lab.er.async_migrate_entries", fail_migrate)
        migrate(hass, {"device_type": Printers.X1C, "serial": "TESTSERIAL"})

    assert updated_versions(hass) == [3]


@pytest.mark.parametrize("data", [MAKERWORLD_DATA, INVENTORY_DATA])
def test_account_entries_migrate_without_printer_data(data):
    hass, registry = make_hass()

    async def fail_migrate(hass, entry_id, callback):
        raise AssertionError("the entity registry must not be touched")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("custom_components.bambu_lab.er.async_get", lambda hass: registry)
        mp.setattr("custom_components.bambu_lab.er.async_migrate_entries", fail_migrate)
        migrate(hass, dict(data))

    assert updated_versions(hass) == [3]


def test_already_current_entry_is_not_migrated():
    hass, registry = make_hass()
    migrate(hass, dict(PRINTER_DATA), version=3)
    hass.config_entries.async_update_entry.assert_not_called()
    registry.async_get_entity_id.assert_not_called()


def test_future_entry_version_is_rejected():
    hass, registry = make_hass()
    entry = SimpleNamespace(version=4, data=dict(PRINTER_DATA), entry_id="TESTENTRY")
    assert asyncio.run(async_migrate_entry(hass, entry)) is False
    hass.config_entries.async_update_entry.assert_not_called()
