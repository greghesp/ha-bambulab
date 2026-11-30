"""Choosing where the file cache lives when the media folder isn't persistent.

In a Docker install without a volume mounted at /media, the media dir lives in the
container's own filesystem and is deleted when the container is recreated to update
Home Assistant. The cache then stays under <config>/media, and a repair issue asks the
user to mount the media folder. Run in a Home Assistant Python environment; they skip
when it is absent.
"""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

pytest.importorskip("homeassistant")

from custom_components.bambu_lab import coordinator as coordinator_module
from custom_components.bambu_lab import file_cache as file_cache_module
from custom_components.bambu_lab.const import DOMAIN
from custom_components.bambu_lab.coordinator import (
    FILE_CACHE_NOT_PERSISTENT_ISSUE,
    FILE_CACHE_ROOT_DATA,
    file_cache_dir,
    prepare_file_cache,
    report_file_cache_storage,
)

SERIAL = "0948AD000000000"


def _hass(tmp_path: Path) -> SimpleNamespace:
    return SimpleNamespace(
        config=SimpleNamespace(
            media_dirs={"local": str(tmp_path / "media")},
            config_dir=str(tmp_path / "config"),
        ),
        data={},
    )


def _write(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


def _set_persistent(monkeypatch, persistent: bool) -> None:
    monkeypatch.setattr(
        file_cache_module, "media_dir_is_persistent", lambda *_: persistent
    )


def test_non_persistent_media_keeps_the_cache_under_config(tmp_path, monkeypatch):
    _set_persistent(monkeypatch, False)
    hass = _hass(tmp_path)
    legacy = tmp_path / "config" / "www" / "media" / "ha-bambulab" / SERIAL
    beta = tmp_path / "media" / "ha-bambulab" / SERIAL
    _write(legacy / "prints" / "old.3mf", b"old")
    _write(beta / "timelapse" / "video.mp4", b"video")

    root, persistent = prepare_file_cache(hass, SERIAL)

    cache = tmp_path / "config" / "media" / "ha-bambulab" / SERIAL
    assert (root, persistent) == (tmp_path / "config" / "media" / "ha-bambulab", False)
    assert (cache / "prints" / "old.3mf").read_bytes() == b"old"
    assert (cache / "timelapse" / "video.mp4").read_bytes() == b"video"
    assert not legacy.exists()
    assert not beta.exists()


def test_persistent_media_takes_the_cache_back_from_config(tmp_path, monkeypatch):
    _set_persistent(monkeypatch, True)
    hass = _hass(tmp_path)
    fallback = tmp_path / "config" / "media" / "ha-bambulab" / SERIAL
    _write(fallback / "prints" / "a.3mf", b"a")

    root, persistent = prepare_file_cache(hass, SERIAL)

    assert (root, persistent) == (tmp_path / "media" / "ha-bambulab", True)
    assert (root / SERIAL / "prints" / "a.3mf").read_bytes() == b"a"
    assert not fallback.exists()


def test_file_cache_dir_uses_the_root_chosen_at_setup(tmp_path):
    hass = _hass(tmp_path)
    assert file_cache_dir(hass, SERIAL) == tmp_path / "media" / "ha-bambulab" / SERIAL

    hass.data[FILE_CACHE_ROOT_DATA] = tmp_path / "config" / "media" / "ha-bambulab"

    assert (
        file_cache_dir(hass, SERIAL)
        == tmp_path / "config" / "media" / "ha-bambulab" / SERIAL
    )


def test_repair_issue_raised_while_media_is_not_persistent(tmp_path, monkeypatch):
    create, delete = MagicMock(), MagicMock()
    monkeypatch.setattr(coordinator_module.issue_registry, "async_create_issue", create)
    monkeypatch.setattr(coordinator_module.issue_registry, "async_delete_issue", delete)
    hass = _hass(tmp_path)
    root = tmp_path / "config" / "media" / "ha-bambulab"

    report_file_cache_storage(hass, root, False)

    create.assert_called_once()
    args, kwargs = create.call_args
    assert args[1:] == (DOMAIN, FILE_CACHE_NOT_PERSISTENT_ISSUE)
    assert kwargs["translation_key"] == FILE_CACHE_NOT_PERSISTENT_ISSUE
    assert kwargs["translation_placeholders"] == {
        "media_dir": str(tmp_path / "media"),
        "cache_dir": str(root),
    }
    delete.assert_not_called()


def test_repair_issue_cleared_once_media_is_persistent(tmp_path, monkeypatch):
    create, delete = MagicMock(), MagicMock()
    monkeypatch.setattr(coordinator_module.issue_registry, "async_create_issue", create)
    monkeypatch.setattr(coordinator_module.issue_registry, "async_delete_issue", delete)
    hass = _hass(tmp_path)

    report_file_cache_storage(hass, tmp_path / "media" / "ha-bambulab", True)

    delete.assert_called_once_with(hass, DOMAIN, FILE_CACHE_NOT_PERSISTENT_ISSUE)
    create.assert_not_called()
