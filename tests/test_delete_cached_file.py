"""Tests for the coordinator's delete_cached_file delegation to pybambu."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("homeassistant")

from custom_components.bambu_lab.coordinator import BambuDataUpdateCoordinator


def _coordinator(deleted_count: int, ok: bool):
    delete = AsyncMock(return_value=(deleted_count, ok))
    coordinator = object.__new__(BambuDataUpdateCoordinator)
    coordinator.get_model = lambda: SimpleNamespace(
        print_job=SimpleNamespace(async_delete_cached_file=delete)
    )
    return coordinator, delete


def test_delete_cached_file_delegates_to_pybambu():
    coordinator, delete = _coordinator(deleted_count=3, ok=True)

    result = asyncio.run(coordinator.delete_cached_file("prints/job.3mf"))

    assert result == {"success": True, "deleted_count": 3}
    delete.assert_awaited_once_with("prints/job.3mf")


@pytest.mark.parametrize("relative_path", ("", None))
def test_delete_cached_file_reports_a_rejected_path(relative_path):
    coordinator, delete = _coordinator(deleted_count=0, ok=False)

    result = asyncio.run(coordinator.delete_cached_file(relative_path))

    assert result == {"success": False, "error": "Invalid file cache path"}
    delete.assert_awaited_once_with(relative_path)
