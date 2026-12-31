"""Checks for filesystem-backed cached file listings."""

import asyncio
import json
import os
import threading
import time
from datetime import datetime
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
        cached_files_metadata=cache.cached_files_metadata,
        print_history_metadata=cache.print_history_metadata,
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
    assert files[0]["placeholder"] is False
    assert Path(cache_root / files[0]["path"].removeprefix("SERIAL/")).is_file()


def test_get_cached_files_lists_a_sidecar_only_entry(tmp_path):
    cache_root = tmp_path / "SERIAL"
    print_dir = cache_root / "prints" / "cache"
    print_dir.mkdir(parents=True)
    # Sidecars landed through SUB_FILE while the 3mf is still on the printer;
    # the manifest reserves its size.
    manifest_file = print_dir / "4096-pending.manifest"
    manifest_file.write_text(
        '{"version": 1, "model_size": 4096, "remote_path": "/pending.3mf"}'
    )
    os.utime(manifest_file, (2000, 2000))
    thumbnail_file = print_dir / "4096-pending.png"
    thumbnail_file.write_bytes(b"mock thumbnail")
    os.utime(thumbnail_file, (1000, 1000))

    job = SimpleNamespace(_client=SimpleNamespace(cache_path=str(cache_root)))
    cache = ModelCache(job)
    print_job = SimpleNamespace(
        cached_files_metadata=cache.cached_files_metadata,
        print_history_metadata=cache.print_history_metadata,
    )
    coordinator = SimpleNamespace(
        hass=SimpleNamespace(
            async_add_executor_job=AsyncMock(side_effect=asyncio.to_thread)
        ),
        get_file_cache_directory=lambda: str(cache_root),
        get_model=lambda: SimpleNamespace(
            info=SimpleNamespace(serial="SERIAL"), print_job=print_job
        ),
    )

    def scan(file_type):
        return BambuDataUpdateCoordinator._get_cached_files(coordinator, file_type)

    coordinator._get_cached_files = scan
    files = asyncio.run(
        BambuDataUpdateCoordinator.get_cached_files(coordinator, "prints")
    )

    assert len(files) == 1
    assert files[0]["filename"] == "4096-pending.3mf"
    assert files[0]["path"] == "SERIAL/prints/cache/4096-pending.3mf"
    assert files[0]["size"] == (print_dir / "4096-pending.png").stat().st_size
    assert files[0]["placeholder"] is False
    assert files[0]["thumbnail_path"] == "SERIAL/prints/cache/4096-pending.png"
    # The entry has no 3mf to stat, so its time comes from its manifest.
    assert files[0]["modified"] == datetime.fromtimestamp(2000).isoformat()


def test_get_cached_files_lists_only_downloaded_timelapse_bytes(tmp_path):
    cache_root = tmp_path / "SERIAL"
    timelapse_dir = cache_root / "timelapse"
    timelapse_dir.mkdir(parents=True)
    thumbnail = timelapse_dir / "video.jpg"
    thumbnail.write_bytes(b"thumbnail")
    (timelapse_dir / "video.manifest").write_text(
        json.dumps(
            {
                "model_size": 4096,
                "model_name": "video.mp4",
                "state": "minimal",
                "model_modified": 2000,
                "effective_time": 2000,
            }
        )
    )

    job = SimpleNamespace(_client=SimpleNamespace(cache_path=str(cache_root)))
    cache = ModelCache(job)
    coordinator = SimpleNamespace(
        get_file_cache_directory=lambda: str(cache_root),
        get_model=lambda: SimpleNamespace(
            info=SimpleNamespace(serial="SERIAL"),
            print_job=SimpleNamespace(
                cached_files_metadata=cache.cached_files_metadata,
                print_history_metadata=cache.print_history_metadata,
            ),
        ),
    )

    files = BambuDataUpdateCoordinator._get_cached_files(coordinator, "timelapse")

    assert len(files) == 1
    assert files[0]["size"] == len(b"thumbnail")
    assert files[0]["path"] == "SERIAL/timelapse/video.mp4"


def test_print_history_lists_a_printer_only_entry(tmp_path):
    """A deleted entry - the manifest stands in for the 3mf that stays on the
    printer - shows in the print history with its name and date, no file path
    and no thumbnail."""
    cache_root = tmp_path / "SERIAL"
    print_dir = cache_root / "prints" / "cache"
    print_dir.mkdir(parents=True)
    model_file = print_dir / "job.3mf"
    model_file.write_bytes(b"mock 3mf")
    # The printer's copy is the newest entry: the history lists it first.
    recent = time.time()
    stand_in = print_dir / "gone.manifest"
    stand_in.write_text(
        json.dumps(
            {
                "version": 1,
                "model_size": 4096,
                "model_name": "gone.3mf",
                "model_modified": recent,
                "state": "placeholder",
            }
        )
    )
    os.utime(stand_in, (recent, recent))

    job = SimpleNamespace(_client=SimpleNamespace(cache_path=str(cache_root)))
    cache = ModelCache(job)
    print_job = SimpleNamespace(
        cached_files_metadata=cache.cached_files_metadata,
        print_history_metadata=cache.print_history_metadata,
    )
    coordinator = SimpleNamespace(
        hass=SimpleNamespace(
            async_add_executor_job=AsyncMock(side_effect=asyncio.to_thread)
        ),
        get_file_cache_directory=lambda: str(cache_root),
        get_model=lambda: SimpleNamespace(
            info=SimpleNamespace(serial="SERIAL"), print_job=print_job
        ),
    )

    def scan(file_type):
        return BambuDataUpdateCoordinator._get_cached_files(coordinator, file_type)

    coordinator._get_cached_files = scan
    files = asyncio.run(
        BambuDataUpdateCoordinator.get_cached_files(coordinator, "prints")
    )

    # Newest first: the printer-only entry (3000) above the cached file.
    assert files[0]["filename"] == "gone.3mf"
    assert files[0]["path"] is None
    assert files[0]["thumbnail_path"] is None
    assert files[0]["cached"] is False
    assert files[0]["placeholder"] is True
    assert files[0]["size"] == 0
    assert files[0]["modified"] == datetime.fromtimestamp(recent).isoformat()
    assert files[1]["filename"] == "job.3mf"
    assert files[1]["cached"] is True
    assert files[1]["placeholder"] is False
