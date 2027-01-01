"""WebSocket commands for long-running Bambu Lab operations."""

from __future__ import annotations

import asyncio
from typing import Any

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback

from .const import DOMAIN, LOGGER, SERVICE_CALL_FUTURES

WEBSOCKET_DOWNLOAD_MODEL = "bambu_lab/download_model_to_cache"
WEBSOCKET_DOWNLOAD_TIMELAPSE = "bambu_lab/download_timelapse_to_cache"
WEBSOCKET_COMMANDS_REGISTERED = f"{DOMAIN}_websocket_commands_registered"


@callback
def async_register_websocket_commands(hass: HomeAssistant) -> None:
    """Register Bambu Lab WebSocket commands once."""
    if hass.data.get(WEBSOCKET_COMMANDS_REGISTERED):
        return
    websocket_api.async_register_command(hass, websocket_download_model_to_cache)
    websocket_api.async_register_command(hass, websocket_download_timelapse_to_cache)
    hass.data[WEBSOCKET_COMMANDS_REGISTERED] = True


@callback
@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): WEBSOCKET_DOWNLOAD_MODEL,
        vol.Required("serial"): str,
        vol.Required("path"): str,
    }
)
def websocket_download_model_to_cache(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Download a model while reporting progress over the WebSocket."""
    coordinator = next(
        (
            value
            for key, value in hass.data.get(DOMAIN, {}).items()
            if key != SERVICE_CALL_FUTURES
            and value.get_model().info.serial == msg["serial"]
        ),
        None,
    )
    if coordinator is None:
        connection.send_error(
            msg["id"], websocket_api.ERR_NOT_FOUND, "Printer not found"
        )
        return

    loop = asyncio.get_running_loop()

    @callback
    def send_progress(percentage: int) -> None:
        connection.send_message(
            websocket_api.event_message(
                msg["id"], {"status": "progress", "progress": percentage}
            )
        )

    def report_progress(percentage: int) -> None:
        loop.call_soon_threadsafe(send_progress, percentage)

    async def download() -> None:
        try:
            local_path = await coordinator.download_model_to_cache(
                msg["path"], report_progress
            )
        except Exception:
            LOGGER.exception(
                "WebSocket download_model_to_cache failed for '%s'", msg["path"]
            )
            connection.send_message(
                websocket_api.event_message(
                    msg["id"],
                    {"status": "error", "message": "Model download failed"},
                )
            )
            return
        await asyncio.sleep(0)
        connection.send_message(
            websocket_api.event_message(
                msg["id"],
                {
                    "status": "complete" if local_path is not None else "error",
                },
            )
        )

    task = hass.async_create_task(
        download(),
        f"Bambu Lab model download: {msg['serial']}/{msg['path']}",
    )
    connection.subscriptions[msg["id"]] = task.cancel
    connection.send_result(msg["id"])


@callback
@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): WEBSOCKET_DOWNLOAD_TIMELAPSE,
        vol.Required("serial"): str,
        vol.Required("path"): str,
    }
)
def websocket_download_timelapse_to_cache(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Download a timelapse while reporting progress over the WebSocket."""
    coordinator = next(
        (
            value
            for key, value in hass.data.get(DOMAIN, {}).items()
            if key != SERVICE_CALL_FUTURES
            and value.get_model().info.serial == msg["serial"]
        ),
        None,
    )
    if coordinator is None:
        connection.send_error(
            msg["id"], websocket_api.ERR_NOT_FOUND, "Printer not found"
        )
        return

    loop = asyncio.get_running_loop()

    @callback
    def send_progress(percentage: int) -> None:
        connection.send_message(
            websocket_api.event_message(
                msg["id"], {"status": "progress", "progress": percentage}
            )
        )

    def report_progress(percentage: int) -> None:
        loop.call_soon_threadsafe(send_progress, percentage)

    async def download() -> None:
        try:
            local_path = await coordinator.download_timelapse_to_cache(
                msg["path"], report_progress
            )
        except Exception:
            LOGGER.exception(
                "WebSocket download_timelapse_to_cache failed for '%s'", msg["path"]
            )
            connection.send_message(
                websocket_api.event_message(
                    msg["id"],
                    {"status": "error", "message": "Timelapse download failed"},
                )
            )
            return
        await asyncio.sleep(0)
        connection.send_message(
            websocket_api.event_message(
                msg["id"],
                {
                    "status": "complete" if local_path is not None else "error",
                },
            )
        )

    task = hass.async_create_task(
        download(),
        f"Bambu Lab timelapse download: {msg['serial']}/{msg['path']}",
    )
    connection.subscriptions[msg["id"]] = task.cancel
    connection.send_result(msg["id"])
