"""Checks for filesystem-backed cached file listings."""

import asyncio
import json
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
    thumbnail_file = print_dir / "job.plate.1.png"
    slice_info_file = print_dir / "job.slice_info.config"
    model_file.write_bytes(b"mock 3mf")
    thumbnail_file.write_bytes(b"mock thumbnail")
    slice_info_file.write_bytes(b"<config />")
    (print_dir / "job.manifest").write_text(
        json.dumps(
            {
                "version": 1,
                "model_size": len(b"mock 3mf"),
                "model_name": "job.3mf",
                "model_modified": 1000,
                "remote_path": "/job.3mf",
                "thumbnail_path": thumbnail_file.name,
            }
        )
    )

    main_thread_id = threading.get_ident()
    scan_thread_ids = []

    async def run_in_executor(function, *args):
        return await asyncio.to_thread(function, *args)

    # get_file_cache_directory() returns the per-serial cache root, so the
    # cache object must scan from there as well.
    job = SimpleNamespace(
        _client=SimpleNamespace(cache_path=str(cache_root), settings={})
    )
    cache = ModelCache(job)
    print_job = SimpleNamespace(
        get_print_history=cache.get_print_history,
        get_timelapse_history=cache.get_timelapse_history,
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
    # The size counts the model and its locally available sidecars.
    assert files[0]["size"] == (
        len(b"mock 3mf") + len(b"mock thumbnail") + len(b"<config />")
    )
    assert files[0]["thumbnail_path"] == "SERIAL/prints/cache/job.plate.1.png"
    assert files[0]["path_exists"] is True
    assert files[0]["slice_info_path_exists"] is True
    assert files[0]["slice_info_path"] == "SERIAL/prints/cache/job.slice_info.config"
    assert Path(cache_root / files[0]["path"].removeprefix("SERIAL/")).is_file()

    slice_info_file.unlink()
    files = BambuDataUpdateCoordinator._get_cached_files(coordinator, "prints")
    assert files[0]["slice_info_path"] == "SERIAL/prints/cache/job.slice_info.config"
    assert files[0]["slice_info_path_exists"] is False

    thumbnail_file.unlink()
    files = BambuDataUpdateCoordinator._get_cached_files(coordinator, "prints")
    assert files == []


def test_get_cached_files_lists_only_downloaded_timelapse_bytes(tmp_path):
    cache_root = tmp_path / "SERIAL"
    timelapse_dir = cache_root / "timelapse"
    timelapse_dir.mkdir(parents=True)
    thumbnail = timelapse_dir / "video.jpg"
    thumbnail.write_bytes(b"thumbnail")
    video = timelapse_dir / "video.mp4"
    video.write_bytes(b"video")
    (timelapse_dir / "video.manifest").write_text(
        json.dumps(
            {
                "model_size": 4096,
                "video_name": "video.mp4",
                "model_modified": 2000,
                "effective_time": 2000,
            }
        )
    )

    job = SimpleNamespace(
        _client=SimpleNamespace(cache_path=str(cache_root), settings={})
    )
    cache = ModelCache(job)
    coordinator = SimpleNamespace(
        get_file_cache_directory=lambda: str(cache_root),
        get_model=lambda: SimpleNamespace(
            info=SimpleNamespace(serial="SERIAL"),
            print_job=SimpleNamespace(
                get_print_history=cache.get_print_history,
                get_timelapse_history=cache.get_timelapse_history,
            ),
        ),
    )

    files = BambuDataUpdateCoordinator._get_cached_files(coordinator, "timelapse")

    assert len(files) == 1
    assert files[0]["size"] == len(b"thumbnail") + len(b"video")
    assert files[0]["path"] == "SERIAL/timelapse/video.mp4"
    assert files[0]["path_exists"] is True
    assert "slice_info_path" not in files[0]

    thumbnail.unlink()
    files = BambuDataUpdateCoordinator._get_cached_files(coordinator, "timelapse")
    assert files == []
