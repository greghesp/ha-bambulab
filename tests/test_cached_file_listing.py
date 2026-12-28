"""Checks for filesystem-backed cached file listings."""

import asyncio
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("homeassistant")

from pybambu.model_cache import ModelCache

from custom_components.bambu_lab.coordinator import BambuDataUpdateCoordinator


def test_get_cached_files_scans_in_executor_and_preserves_metadata(tmp_path):
    cache_root = tmp_path / "SERIAL"
    print_dir = cache_root / "prints" / "cache"
    print_dir.mkdir(parents=True)
    model_file = print_dir / "job.3mf"
    thumbnail_file = print_dir / "job.jpg"
    model_file.write_bytes(b"mock 3mf")
    thumbnail_file.write_bytes(b"mock thumbnail")

    main_thread_id = threading.get_ident()
    scan_thread_ids = []

    async def run_in_executor(function, *args):
        return await asyncio.to_thread(function, *args)

    # get_file_cache_directory() returns the per-serial cache root, so the
    # cache object must scan from there as well.
    job = SimpleNamespace(_client=SimpleNamespace(cache_path=str(cache_root)))
    cache = ModelCache(job)
    print_job = SimpleNamespace(
        list_cached_files=cache.list_cached_files,
        cached_file_size=cache.cached_file_size,
    )
    coordinator = SimpleNamespace(
        hass=SimpleNamespace(
            async_add_executor_job=AsyncMock(side_effect=run_in_executor)
        ),
        get_file_cache_directory=lambda: str(cache_root),
        get_model=lambda: SimpleNamespace(
            info=SimpleNamespace(serial="SERIAL"), print_job=print_job
        ),
    )

    def scan(file_type):
        scan_thread_ids.append(threading.get_ident())
        return BambuDataUpdateCoordinator._get_cached_files(coordinator, file_type)

    coordinator._get_cached_files = scan
    files = asyncio.run(
        BambuDataUpdateCoordinator.get_cached_files(coordinator, "prints")
    )

    assert scan_thread_ids and scan_thread_ids[0] != main_thread_id
    coordinator.hass.async_add_executor_job.assert_awaited_once()
    assert files[0]["filename"] == "job.3mf"
    assert files[0]["path"] == "SERIAL/prints/cache/job.3mf"
    assert files[0]["type"] == "prints"
    # The size counts the thumbnail sidecar pruned with the file.
    assert files[0]["size"] == len(b"mock 3mf") + len(b"mock thumbnail")
    assert files[0]["thumbnail_path"] == "SERIAL/prints/cache/job.jpg"
    assert Path(cache_root / files[0]["path"].removeprefix("SERIAL/")).is_file()
