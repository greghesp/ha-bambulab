"""Config entry migration checks for printer entities and option settings.

Optional entity checks, they need HA.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

pytest.importorskip("homeassistant")

from homeassistant.helpers import entity_registry as er

from custom_components.bambu_lab import (
    _DISABLED_BY_DEFAULT_KEYS,
    _SWAPTEK_LEGACY_TO_CANONICAL,
    async_migrate_entry,
)
from custom_components.bambu_lab.definitions import PRINTER_SENSORS
from custom_components.bambu_lab.pybambu.const import Printers

SERIAL = "TESTSERIAL"
PRINTER_DATA = {"device_type": Printers.P3C, "serial": SERIAL}  # swaptek printer
NON_SWAPTEK_DATA = {"device_type": Printers.X1C, "serial": SERIAL}
MAKERWORLD_DATA = {"entry_type": "makerworld", "email": "someone@example.com"}
INVENTORY_DATA = {"entry_type": "filament_inventory", "email": "someone@example.com"}
V1_DATA = {
    "device_type": Printers.X1C,
    "serial": SERIAL,
    "host": "192.168.1.50",
    "username": "bblp",
    "access_code": "12345678",
}

DISABLED_KEY = sorted(_DISABLED_BY_DEFAULT_KEYS)[0]
INTEGRATION = er.RegistryEntryDisabler.INTEGRATION
USER = er.RegistryEntryDisabler.USER


# --- helpers ---------------------------------------------------------------


def reg_entry(key, *, serial=SERIAL, disabled_by=None, domain="sensor"):
    """A registry entry double for the given unique_id key."""
    return SimpleNamespace(
        domain=domain,
        platform="bambu_lab",
        unique_id=f"{serial}_{key}",
        entity_id=f"{domain}.{key}" if serial == SERIAL else f"{domain}.{serial}_{key}",
        disabled_by=disabled_by,
    )


def make_hass():
    def update_entry(entry, **kwargs):
        # Like the real thing: mutates the live entry in place.
        for name, value in kwargs.items():
            setattr(entry, name, value)

    return SimpleNamespace(
        config_entries=SimpleNamespace(
            async_update_entry=MagicMock(side_effect=update_entry)
        )
    )


def make_registry(entries):
    registry = MagicMock()
    registry.migrate_calls = 0

    def get_entity_id(domain, platform, unique_id):
        return next(
            (
                e.entity_id
                for e in entries
                if (e.domain, e.platform, e.unique_id) == (domain, platform, unique_id)
            ),
            None,
        )

    def remove(entity_id):
        entries[:] = [e for e in entries if e.entity_id != entity_id]

    registry.async_get_entity_id.side_effect = get_entity_id
    registry.async_remove.side_effect = remove
    return registry


def migrate(data, entries=(), version=2, disabled_keys=None, options=None):
    """Run async_migrate_entry against fake registry entries.

    The patched async_migrate_entries applies each callback to every entry in
    order and applies the returned updates, as HA does.
    """
    entries = list(entries)
    hass = make_hass()
    registry = make_registry(entries)

    async def run_migrate(hass, entry_id, callback):
        registry.migrate_calls += 1
        for reg in list(entries):
            updates = callback(reg) or {}
            for name, value in updates.items():
                setattr(reg, "unique_id" if name == "new_unique_id" else name, value)

    entry = SimpleNamespace(
        version=version,
        data=dict(data),
        options=dict(options or {}),
        entry_id="TESTENTRY",
    )

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("custom_components.bambu_lab.er.async_get", lambda hass: registry)
        mp.setattr("custom_components.bambu_lab.er.async_migrate_entries", run_migrate)
        if disabled_keys is not None:
            mp.setattr(
                "custom_components.bambu_lab._DISABLED_BY_DEFAULT_KEYS", disabled_keys
            )
        assert asyncio.run(async_migrate_entry(hass, entry)) is True

    return hass, entry, registry, entries


def updated_versions(hass):
    return [
        call.kwargs["version"]
        for call in hass.config_entries.async_update_entry.call_args_list
        if "version" in call.kwargs
    ]


def by_unique_id(entries):
    return {e.unique_id: e for e in entries}


# --- swaptek unique_id rename ------------------------------------------------


def test_swaptek_legacy_ids_become_canonical():
    entries = [reg_entry(old) for old in _SWAPTEK_LEGACY_TO_CANONICAL]
    entries.append(reg_entry("filter_state"))  # not on the map

    hass, entry, registry, entries = migrate(PRINTER_DATA, entries)

    expected = {f"{SERIAL}_{new}" for new in _SWAPTEK_LEGACY_TO_CANONICAL.values()}
    expected.add(f"{SERIAL}_filter_state")
    assert {e.unique_id for e in entries} == expected
    assert updated_versions(hass) == [3, 4]
    registry.async_remove.assert_not_called()


def test_canonical_entry_alongside_legacy_drops_the_stale_one():
    # part_fan maps to cooling_fan; the registry already has cooling_fan.
    stale = reg_entry("part_fan")
    canonical = reg_entry("cooling_fan")

    hass, entry, registry, entries = migrate(PRINTER_DATA, [stale, canonical])

    registry.async_remove.assert_called_once_with("sensor.part_fan")
    assert entries == [canonical]
    assert updated_versions(hass) == [3, 4]


def test_non_swaptek_printer_does_not_rename_ids():
    entries = [reg_entry(old) for old in _SWAPTEK_LEGACY_TO_CANONICAL]

    hass, entry, registry, entries = migrate(NON_SWAPTEK_DATA, entries)

    assert {e.unique_id for e in entries} == {
        f"{SERIAL}_{old}" for old in _SWAPTEK_LEGACY_TO_CANONICAL
    }
    assert updated_versions(hass) == [3, 4]


# --- default-disabled entities -----------------------------------------------


@pytest.mark.parametrize("data", [PRINTER_DATA, NON_SWAPTEK_DATA])
@pytest.mark.parametrize("key", sorted(_DISABLED_BY_DEFAULT_KEYS))
def test_enabled_entity_is_disabled_by_integration(data, key):
    enabled = reg_entry(key)

    hass, entry, registry, entries = migrate(data, [enabled])

    assert enabled.disabled_by == INTEGRATION
    assert updated_versions(hass) == [3, 4]


def test_already_disabled_entities_are_left_alone():
    user_disabled = reg_entry(DISABLED_KEY, disabled_by=USER)
    # A second key (or the same key on another domain) disabled by the integration.
    integration_disabled = reg_entry(
        DISABLED_KEY, domain="binary_sensor", disabled_by=INTEGRATION
    )

    migrate(NON_SWAPTEK_DATA, [user_disabled, integration_disabled])

    assert user_disabled.disabled_by == USER
    assert integration_disabled.disabled_by == INTEGRATION


def test_unrelated_and_other_device_entities_are_not_disabled():
    unrelated = reg_entry("print_status")
    suffix_match = reg_entry(f"extra_{DISABLED_KEY}")  # same suffix, different key
    other_printer = reg_entry(DISABLED_KEY, serial="OTHERSERIAL")

    migrate(NON_SWAPTEK_DATA, [unrelated, suffix_match, other_printer])

    assert unrelated.disabled_by is None
    assert suffix_match.disabled_by is None
    assert other_printer.disabled_by is None


def test_rename_runs_before_disable():
    # Disable keyed on the canonical name; the entry starts out with the legacy one.
    legacy = reg_entry("part_fan")

    migrate(PRINTER_DATA, [legacy], disabled_keys={"cooling_fan"})

    assert legacy.unique_id == f"{SERIAL}_cooling_fan"
    assert legacy.disabled_by == INTEGRATION


@pytest.mark.parametrize("legacy_count", [None, "0"])
def test_no_timelapse_cache_defaults_off_and_disables_sensor(legacy_count):
    options = {} if legacy_count is None else {"timelapse_cache_count": legacy_count}
    sensor = reg_entry("last_timelapse")

    _, entry, _, _ = migrate(NON_SWAPTEK_DATA, [sensor], options=options)

    assert entry.options["enable_download_latest_timelapse"] is False
    assert entry.options["enable_automatic_timelapse_cleanup"] is False
    assert "download_latest_timelapse_enabled" not in entry.options
    assert sensor.disabled_by == INTEGRATION


@pytest.mark.parametrize("legacy_count", [1, 10, "10"])
def test_positive_timelapse_cache_enables_cleanup(legacy_count):
    sensor = reg_entry("last_timelapse")

    _, entry, _, _ = migrate(
        NON_SWAPTEK_DATA,
        [sensor],
        options={"timelapse_cache_count": legacy_count},
    )

    assert entry.options["enable_download_latest_timelapse"] is True
    assert entry.options["enable_automatic_timelapse_cleanup"] is True
    assert sensor.disabled_by is None


def test_unlimited_legacy_timelapse_cache_defaults_on_without_disabling_sensor():
    sensor = reg_entry("last_timelapse")

    _, entry, _, _ = migrate(
        NON_SWAPTEK_DATA,
        [sensor],
        options={"timelapse_cache_count": "-1"},
    )

    assert entry.options["enable_download_latest_timelapse"] is True
    assert entry.options["enable_automatic_timelapse_cleanup"] is False
    assert "download_latest_timelapse_enabled" not in entry.options
    assert sensor.disabled_by is None


def test_migration_replaces_legacy_latest_timelapse_setting():
    _, entry, _, _ = migrate(
        NON_SWAPTEK_DATA,
        version=3,
        options={"download_latest_timelapse_enabled": True},
    )

    assert entry.options["enable_download_latest_timelapse"] is True
    assert "download_latest_timelapse_enabled" not in entry.options


def test_v3_positive_timelapse_count_enables_cleanup():
    _, entry, _, _ = migrate(
        NON_SWAPTEK_DATA,
        version=3,
        options={"timelapse_cache_count": "5"},
    )

    assert entry.options["enable_download_latest_timelapse"] is True
    assert entry.options["enable_automatic_timelapse_cleanup"] is True


def test_last_timelapse_is_disabled_by_default_for_new_entities():
    description = next(
        sensor for sensor in PRINTER_SENSORS if sensor.key == "last_timelapse"
    )

    assert description.entity_registry_enabled_default is False


# --- version chaining and early exits -----------------------------------------


def test_v1_entry_chains_through_v2_to_v4():
    enabled = reg_entry(DISABLED_KEY)

    hass, entry, registry, entries = migrate(V1_DATA, [enabled], version=1)

    assert updated_versions(hass) == [2, 3, 4]
    assert entry.version == 4
    assert entry.data == {"device_type": Printers.X1C, "serial": SERIAL}
    assert enabled.disabled_by == INTEGRATION


@pytest.mark.parametrize("data", [MAKERWORLD_DATA, INVENTORY_DATA])
def test_account_entries_migrate_without_printer_data(data):
    hass, entry, registry, entries = migrate(data, [reg_entry(DISABLED_KEY)])

    assert registry.migrate_calls == 0, "the entity registry must not be touched"
    assert updated_versions(hass) == [4]


def test_already_current_entry_is_not_migrated():
    # A user who re-enabled an entity after upgrading must not have it disabled again.
    reenabled = reg_entry(DISABLED_KEY)

    hass, entry, registry, entries = migrate(PRINTER_DATA, [reenabled], version=4)

    hass.config_entries.async_update_entry.assert_not_called()
    assert registry.migrate_calls == 0
    assert reenabled.disabled_by is None


def test_future_entry_version_is_rejected():
    hass = make_hass()
    entry = SimpleNamespace(version=5, data=dict(PRINTER_DATA), entry_id="TESTENTRY")

    assert asyncio.run(async_migrate_entry(hass, entry)) is False
    hass.config_entries.async_update_entry.assert_not_called()
