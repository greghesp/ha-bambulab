"""Security checks for the authenticated ensure-cache-file API."""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

pytest.importorskip("homeassistant")

from custom_components.bambu_lab import EnsureCacheFileAPIView
from custom_components.bambu_lab.const import DOMAIN
from custom_components.bambu_lab import _resolve_cached_print_upload_paths


def test_resolves_cache_paths_within_shared_root(tmp_path):
    cache_root = tmp_path / "ha-bambulab"
    cached_file = cache_root / "OTHER-SERIAL" / "prints" / "cache" / "job.3mf"
    cached_file.parent.mkdir(parents=True)
    cached_file.write_bytes(b"mock 3mf")

    resolved = _resolve_cached_print_upload_paths(
        cache_root, "OTHER-SERIAL/prints/cache/job.3mf"
    )

    assert resolved == (cached_file.resolve(), "/cache/job.3mf")


@pytest.mark.parametrize(
    "cache_path",
    (
        "SERIAL/prints/../../../../config/secrets.yaml.3mf",
        "../SERIAL/prints/job.3mf",
        "/config/prints/job.3mf",
        "C:/SERIAL/prints/job.3mf",
        "SERIAL\\prints\\job.3mf",
        "SERIAL/prints/job.gcode",
    ),
)
def test_rejects_unsafe_cache_paths(tmp_path, cache_path):
    assert _resolve_cached_print_upload_paths(tmp_path, cache_path) is None


def test_rejects_symlink_that_resolves_outside_cache(tmp_path):
    cache_root = tmp_path / "ha-bambulab"
    printer_prints = cache_root / "SERIAL" / "prints"
    printer_prints.mkdir(parents=True)
    outside_file = tmp_path / "outside.3mf"
    outside_file.write_bytes(b"private")
    (printer_prints / "job.3mf").symlink_to(outside_file)

    assert _resolve_cached_print_upload_paths(
        cache_root, "SERIAL/prints/job.3mf"
    ) is None


def test_api_rejects_traversal_before_ftp_access(tmp_path):
    coordinator = MagicMock()
    coordinator.get_model().info.serial = "SERIAL"
    coordinator.get_file_cache_directory.return_value = str(
        tmp_path / "ha-bambulab" / "SERIAL"
    )
    coordinator.get_model().print_job.async_ftp_file_check = AsyncMock()
    coordinator.get_model().print_job.async_ftp_upload_file = AsyncMock()
    hass = SimpleNamespace(data={DOMAIN: {"entry": coordinator}})
    request = SimpleNamespace(
        json=AsyncMock(
            return_value={
                "serial": "SERIAL",
                "cache_path": "SERIAL/prints/../../../../config/secrets.yaml.3mf",
                "expected_size": 1,
            }
        )
    )

    response = asyncio.run(EnsureCacheFileAPIView(hass).post(request))

    assert response.status == 400
    coordinator.get_model().print_job.async_ftp_file_check.assert_not_awaited()
    coordinator.get_model().print_job.async_ftp_upload_file.assert_not_awaited()
