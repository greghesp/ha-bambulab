"""Optional checks for the download_model_to_cache service.

Run in a Home Assistant Python environment; they skip when it is absent. No MQTT
connection is made.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

pytest.importorskip("homeassistant")

from homeassistant.core import Event

from custom_components.bambu_lab.const import (
    DOMAIN,
    SERVICE_CALL_EVENT,
    SERVICE_CALL_FUTURES,
    SERVICE_CALL_ID,
)
from custom_components.bambu_lab.coordinator import BambuDataUpdateCoordinator


def _coordinator():
    print_job = SimpleNamespace(
        async_download_model_to_cache=AsyncMock(return_value="/cache/model.3mf"),
        async_download_timelapse_to_cache=AsyncMock(
            return_value="/cache/timelapse.mp4"
        ),
    )
    model = SimpleNamespace(
        print_job=print_job, print_fun=SimpleNamespace(mqtt_signature_required=True)
    )
    coordinator = object.__new__(BambuDataUpdateCoordinator)
    coordinator._is_service_call_for_me = lambda data: True
    coordinator.get_model = lambda: model
    coordinator._run_service_call = MagicMock(
        side_effect=AssertionError("must not use the MQTT path")
    )
    return coordinator, print_job


def _call(coordinator, data, service):
    async def run():
        future = asyncio.get_running_loop().create_future()
        coordinator._hass = SimpleNamespace(
            data={DOMAIN: {SERVICE_CALL_FUTURES: {"id": future}}}
        )
        await coordinator._handle_service_call_event(
            Event(
                SERVICE_CALL_EVENT, {"service": service, SERVICE_CALL_ID: "id", **data}
            )
        )
        return future.result()

    return asyncio.run(run())


def test_download_fetches_the_printer_model_locally():
    coordinator, print_job = _coordinator()

    # The printer requires signed MQTT here, which blocks control actions but not a cache fetch.
    assert (
        _call(
            coordinator, {"path": "/cache/model.3mf"}, service="download_model_to_cache"
        )
        is True
    )

    print_job.async_download_model_to_cache.assert_awaited_once_with(
        "/cache/model.3mf", metadata_only=False
    )
    coordinator._run_service_call.assert_not_called()


def test_download_can_fetch_metadata_only():
    coordinator, print_job = _coordinator()

    assert (
        _call(
            coordinator,
            {"path": "/cache/model.3mf", "metadata_only": True},
            service="download_model_to_cache",
        )
        is True
    )

    print_job.async_download_model_to_cache.assert_awaited_once_with(
        "/cache/model.3mf", metadata_only=True
    )


def test_download_reports_a_refused_fetch():
    coordinator, print_job = _coordinator()
    print_job.async_download_model_to_cache = AsyncMock(return_value=None)

    assert (
        _call(
            coordinator, {"path": "/cache/gone.3mf"}, service="download_model_to_cache"
        )
        is False
    )


def test_download_requires_a_path():
    coordinator, print_job = _coordinator()

    assert _call(coordinator, {}, service="download_model_to_cache") is False

    print_job.async_download_model_to_cache.assert_not_awaited()


def test_download_fetches_the_printer_timelapse_locally():
    coordinator, print_job = _coordinator()

    assert (
        _call(
            coordinator,
            {"path": "/timelapse/video.mp4"},
            service="download_timelapse_to_cache",
        )
        is True
    )
    print_job.async_download_timelapse_to_cache.assert_awaited_once_with(
        "/timelapse/video.mp4", thumbnail_only=False
    )
    coordinator._run_service_call.assert_not_called()


def test_timelapse_download_can_fetch_the_thumbnail_only():
    coordinator, print_job = _coordinator()

    assert (
        _call(
            coordinator,
            {"path": "/timelapse/video.mp4", "thumbnail_only": True},
            service="download_timelapse_to_cache",
        )
        is True
    )
    print_job.async_download_timelapse_to_cache.assert_awaited_once_with(
        "/timelapse/video.mp4", thumbnail_only=True
    )


def test_timelapse_download_requires_a_path():
    coordinator, print_job = _coordinator()

    assert _call(coordinator, {}, service="download_timelapse_to_cache") is False
    print_job.async_download_timelapse_to_cache.assert_not_awaited()
