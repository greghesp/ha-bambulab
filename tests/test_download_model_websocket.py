"""Tests for the long-running model download WebSocket command."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.bambu_lab.const import DOMAIN
from custom_components.bambu_lab.websocket import (
    websocket_download_model_to_cache,
    websocket_download_timelapse_to_cache,
)


@pytest.mark.parametrize(
    "result, terminal",
    [
        ("/local/model.3mf", {"status": "complete"}),
        (None, {"status": "error", "message": "Model download failed"}),
    ],
)
def test_download_model_websocket_reports_progress(result, terminal):
    async def run():
        async def download(path, progress_callback):
            assert path == "/cache/model.3mf"
            progress_callback(42)
            return result

        coordinator = SimpleNamespace(
            get_model=lambda: SimpleNamespace(info=SimpleNamespace(serial="SERIAL")),
            download_model_to_cache=AsyncMock(side_effect=download),
        )
        hass = SimpleNamespace(
            data={DOMAIN: {"entry": coordinator}},
            async_create_task=lambda coroutine, _name: asyncio.create_task(coroutine),
        )
        connection = SimpleNamespace(
            user=SimpleNamespace(is_admin=True),
            subscriptions={},
            send_result=MagicMock(),
            send_message=MagicMock(),
            send_error=MagicMock(),
        )

        websocket_download_model_to_cache(
            hass,
            connection,
            {
                "id": 1,
                "type": "bambu_lab/download_model_to_cache",
                "serial": "SERIAL",
                "path": "/cache/model.3mf",
            },
        )
        await asyncio.sleep(0)
        await asyncio.sleep(0)

        connection.send_result.assert_called_once_with(1)
        events = [call.args[0] for call in connection.send_message.call_args_list]
        assert events == [
            {"id": 1, "type": "event", "event": {"status": "progress", "progress": 42}},
            {"id": 1, "type": "event", "event": terminal},
        ]

    asyncio.run(run())


def test_download_model_websocket_rejects_unknown_printer():
    hass = SimpleNamespace(data={DOMAIN: {}})
    connection = SimpleNamespace(
        user=SimpleNamespace(is_admin=True),
        send_error=MagicMock(),
    )

    websocket_download_model_to_cache(
        hass,
        connection,
        {
            "id": 1,
            "type": "bambu_lab/download_model_to_cache",
            "serial": "MISSING",
            "path": "/model.3mf",
        },
    )

    connection.send_error.assert_called_once()


def test_download_timelapse_websocket_reports_progress():
    async def run():
        async def download(path, progress_callback):
            assert path == "/timelapse/video.mp4"
            progress_callback(75)
            return "/local/video.mp4"

        coordinator = SimpleNamespace(
            get_model=lambda: SimpleNamespace(info=SimpleNamespace(serial="SERIAL")),
            download_timelapse_to_cache=AsyncMock(side_effect=download),
        )
        hass = SimpleNamespace(
            data={DOMAIN: {"entry": coordinator}},
            async_create_task=lambda coroutine, _name: asyncio.create_task(coroutine),
        )
        connection = SimpleNamespace(
            user=SimpleNamespace(is_admin=True),
            subscriptions={},
            send_result=MagicMock(),
            send_message=MagicMock(),
            send_error=MagicMock(),
        )

        websocket_download_timelapse_to_cache(
            hass,
            connection,
            {
                "id": 2,
                "type": "bambu_lab/download_timelapse_to_cache",
                "serial": "SERIAL",
                "path": "/timelapse/video.mp4",
            },
        )
        await asyncio.sleep(0)
        await asyncio.sleep(0)

        events = [call.args[0] for call in connection.send_message.call_args_list]
        assert events == [
            {"id": 2, "type": "event", "event": {"status": "progress", "progress": 75}},
            {"id": 2, "type": "event", "event": {"status": "complete"}},
        ]

    asyncio.run(run())
