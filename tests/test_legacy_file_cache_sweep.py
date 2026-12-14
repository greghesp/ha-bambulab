"""Caches of printers that are not set up must also leave www/ (#2432).

Runs in a Home Assistant Python environment; skips when it is absent.
"""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

pytest.importorskip("homeassistant")

import custom_components.bambu_lab as bambu_lab
from custom_components.bambu_lab.const import ENTRY_TYPE, ENTRY_TYPE_MAKERWORLD
from custom_components.bambu_lab.coordinator import FILE_CACHE_ROOT_DATA


def _write(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


def _hass(tmp_path: Path, entries):
    hass = MagicMock()
    hass.config.config_dir = str(tmp_path / "config")
    hass.config.media_dirs = {"local": str(tmp_path / "media")}
    hass.data = {FILE_CACHE_ROOT_DATA: tmp_path / "media" / "ha-bambulab"}
    hass.config_entries.async_entries.return_value = entries

    async def run(func, *args):
        return func(*args)

    hass.async_add_executor_job = run
    return hass


def _entry(serial):
    return SimpleNamespace(data={"serial": serial})


ENTRIES = [
    _entry("BBB"),
    _entry("AAA"),
    SimpleNamespace(data={ENTRY_TYPE: ENTRY_TYPE_MAKERWORLD}),
]


def test_lowest_serial_moves_caches_of_printers_not_set_up(tmp_path):
    legacy = tmp_path / "config" / "www" / "media" / "ha-bambulab"
    media = tmp_path / "media" / "ha-bambulab"
    _write(legacy / "AAA" / "prints" / "a.3mf", b"a")
    _write(legacy / "BBB" / "prints" / "b.3mf", b"b")
    _write(legacy / "REMOVED" / "prints" / "r.3mf", b"r")
    hass = _hass(tmp_path, ENTRIES)

    asyncio.run(bambu_lab._async_migrate_other_legacy_file_caches(hass, _entry("AAA")))

    # Printers that are set up move their own cache in their own setup.
    assert (legacy / "AAA" / "prints" / "a.3mf").exists()
    assert (legacy / "BBB" / "prints" / "b.3mf").exists()
    assert (media / "REMOVED" / "prints" / "r.3mf").read_bytes() == b"r"
    assert not (legacy / "REMOVED").exists()
    hass.config_entries.async_entries.assert_called_once_with(
        bambu_lab.DOMAIN, include_ignore=False, include_disabled=False
    )


def test_other_printers_do_not_sweep(tmp_path):
    legacy = tmp_path / "config" / "www" / "media" / "ha-bambulab"
    _write(legacy / "REMOVED" / "r.3mf", b"r")
    hass = _hass(tmp_path, ENTRIES)

    asyncio.run(bambu_lab._async_migrate_other_legacy_file_caches(hass, _entry("BBB")))

    assert (legacy / "REMOVED" / "r.3mf").exists()


def test_uses_the_cache_root_chosen_at_setup(tmp_path):
    # When the media dir isn't persistent the cache lives under <config>/media (#2402).
    legacy = tmp_path / "config" / "www" / "media" / "ha-bambulab"
    fallback = tmp_path / "config" / "media" / "ha-bambulab"
    _write(legacy / "REMOVED" / "r.3mf", b"r")
    hass = _hass(tmp_path, ENTRIES)
    hass.data[FILE_CACHE_ROOT_DATA] = fallback

    asyncio.run(bambu_lab._async_migrate_other_legacy_file_caches(hass, _entry("AAA")))

    assert (fallback / "REMOVED" / "r.3mf").read_bytes() == b"r"
    assert not (tmp_path / "media" / "ha-bambulab" / "REMOVED").exists()


def test_skips_when_the_file_cache_could_not_be_prepared(tmp_path):
    legacy = tmp_path / "config" / "www" / "media" / "ha-bambulab"
    _write(legacy / "REMOVED" / "r.3mf", b"r")
    hass = _hass(tmp_path, ENTRIES)
    hass.data = {}

    asyncio.run(bambu_lab._async_migrate_other_legacy_file_caches(hass, _entry("AAA")))

    assert (legacy / "REMOVED" / "r.3mf").exists()
