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


def _write(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


def _hass(tmp_path: Path, entries):
    hass = MagicMock()
    hass.data = {}
    hass.config.config_dir = str(tmp_path / "config")
    hass.config.media_dirs = {"local": str(tmp_path / "media")}
    hass.config_entries.async_entries.return_value = entries

    async def run(func, *args):
        return func(*args)

    hass.async_add_executor_job = run
    return hass


def test_moves_caches_of_printers_not_set_up_once(tmp_path):
    legacy = tmp_path / "config" / "www" / "media" / "ha-bambulab"
    media = tmp_path / "media" / "ha-bambulab"
    _write(legacy / "ACTIVE" / "prints" / "a.3mf", b"a")
    _write(legacy / "REMOVED" / "prints" / "b.3mf", b"b")
    entries = [
        SimpleNamespace(data={"serial": "ACTIVE"}),
        SimpleNamespace(data={ENTRY_TYPE: ENTRY_TYPE_MAKERWORLD}),
    ]
    hass = _hass(tmp_path, entries)

    asyncio.run(bambu_lab._async_migrate_other_legacy_file_caches(hass))

    # The active printer moves its own cache in its own setup.
    assert (legacy / "ACTIVE" / "prints" / "a.3mf").exists()
    assert (media / "REMOVED" / "prints" / "b.3mf").read_bytes() == b"b"
    assert not (legacy / "REMOVED").exists()
    hass.config_entries.async_entries.assert_called_once_with(
        bambu_lab.DOMAIN, include_ignore=False, include_disabled=False
    )

    # A second printer's setup does not sweep again.
    _write(legacy / "LATER" / "c.3mf", b"c")
    asyncio.run(bambu_lab._async_migrate_other_legacy_file_caches(hass))
    assert (legacy / "LATER" / "c.3mf").exists()
