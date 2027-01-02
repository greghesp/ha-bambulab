"""The Bambu Lab component."""

import asyncio
import mimetypes
import os
import uuid
from datetime import datetime
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

import voluptuous as vol
from aiohttp import web
from homeassistant.components.diagnostics import async_redact_data
from homeassistant.components.http import HomeAssistantView
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    SupportsResponse,
    callback,
)
from homeassistant.helpers import (
    config_validation as cv,
)
from homeassistant.helpers import (
    entity_registry as er,
)
from homeassistant.helpers import (
    issue_registry,
)
from homeassistant.helpers.typing import ConfigType

from .account_discovery import account_issue_id, start_account_discovery
from .ams_heater_controller import async_setup_ams_heaters
from .config_flow import CONFIG_VERSION
from .const import (
    DEFAULT_FILAMENT_INVENTORY_INTERVAL,
    DOMAIN,
    ENTRY_TYPE,
    ENTRY_TYPE_FILAMENT_INVENTORY,
    ENTRY_TYPE_MAKERWORLD,
    FILAMENT_INVENTORY_DATA,
    LOGGER,
    MAKERWORLD_DATA,
    OPTION_FILAMENT_INVENTORY_INTERVAL,
    PLATFORMS,
    SERVICE_CALL_EVENT,
    SERVICE_CALL_FUTURES,
    SERVICE_CALL_ID,
)
from .coordinator import (
    FILE_CACHE_ROOT_DATA,
    BambuDataUpdateCoordinator,
    prepare_file_cache,
    report_file_cache_storage,
)
from .diagnostics import TO_REDACT
from .filamentinventory import BambuFilamentCoordinator, async_get_filament_inventory
from .frontend import BambuLabCardRegistration
from .log_redaction import install_logging_filter, register_auth_token, register_serial
from .makerworld import create_makerworld_coordinator
from .payload_processors import create_processor_stores
from .pybambu.bambu_cloud import BambuCloud
from .pybambu.const import SWAPTEK_TOOL_COUNT
from .pybambu.utils import normalize_service_target
from .websocket import async_register_websocket_commands

CONF_KEEP_CARDS = "keep_cards_registered"
DATA_KEEP_CARDS = f"{DOMAIN}_keep_cards_registered"

CONFIG_SCHEMA = vol.Schema(
    {vol.Optional(DOMAIN): {vol.Optional(CONF_KEEP_CARDS): cv.boolean}},
    extra=vol.ALLOW_EXTRA,
)


class PrintHistoryAPIView(HomeAssistantView):
    """API endpoint for print history data from all printers."""

    url = "/api/bambu_lab/print_history"
    name = "api:bambu_lab:print_history"
    requires_auth = True

    def __init__(self, hass: HomeAssistant):
        """Initialize the view."""
        self.hass = hass

    async def get(self, request: web.Request) -> web.Response:
        """Handle GET request for print history from all printers."""
        try:
            # Get query parameters for filtering
            serial_filter = request.query.get("serial")  # Optional filter by serial

            all_files = []
            total_size_bytes = 0

            # Iterate through all coordinators
            for entry_id in self.hass.data[DOMAIN]:
                if entry_id == SERVICE_CALL_FUTURES:
                    continue

                coordinator = self.hass.data[DOMAIN][entry_id]
                printer_info = coordinator.get_model().info

                # Apply serial filter if provided
                if serial_filter and printer_info.serial != serial_filter:
                    continue

                # Get cached files for this printer
                try:
                    files = await coordinator.get_cached_files(file_type="prints")

                    # Get the device ID from the device registry
                    hadevice = coordinator.get_ha_printer_device()
                    device_id = hadevice.id if hadevice else None

                    printer_name = coordinator.printer_display_name()

                    # Add printer information to each file entry
                    for file_info in files:
                        total_size_bytes = total_size_bytes + file_info["size"]
                        file_info.update(
                            {
                                "printer_serial": printer_info.serial,
                                "printer_device_id": device_id,
                                "printer_name": printer_name,
                                "printer_model": printer_info.device_type,  # Add printer model
                            }
                        )
                        all_files.append(file_info)

                except Exception as e:
                    LOGGER.error(
                        f"Error getting files for printer {printer_info.serial}: {e}"
                    )
                    continue

            # Sort by modification time (newest first)
            all_files.sort(key=lambda x: x.get("modified", 0), reverse=True)

            # Format the response
            response_data = {
                "files": all_files,
                "total_files": len(all_files),
                "total_size_bytes": total_size_bytes,
                "total_printers": len(set(f["printer_serial"] for f in all_files)),
                "timestamp": datetime.now().isoformat(),
            }

            if serial_filter:
                response_data["filtered_by_serial"] = serial_filter

            LOGGER.debug(
                f"Print history response: {len(all_files)} files from {response_data['total_printers']} printers"
            )

            return web.json_response(response_data)

        except Exception as e:
            LOGGER.error(f"Error in print history API: {e}")
            return web.json_response({"error": "Internal server error"}, status=500)


class VideoAPIView(HomeAssistantView):
    """API endpoint for video data from all printers."""

    url = "/api/bambu_lab/videos"
    name = "api:bambu_lab:videos"
    requires_auth = True

    def __init__(self, hass: HomeAssistant):
        """Initialize the view."""
        self.hass = hass

    async def get(self, request: web.Request) -> web.Response:
        """Handle GET request for videos from all printers."""
        try:
            # Get query parameters for filtering
            serial_filter = request.query.get("serial")  # Optional filter by serial

            all_videos = []
            total_size_bytes = 0

            # Iterate through all coordinators
            for entry_id in self.hass.data[DOMAIN]:
                if entry_id == SERVICE_CALL_FUTURES:
                    continue

                coordinator = self.hass.data[DOMAIN][entry_id]
                printer_info = coordinator.get_model().info

                # Apply serial filter if provided
                if serial_filter and printer_info.serial != serial_filter:
                    continue

                # Get cached files for this printer (videos)
                try:
                    files = await coordinator.get_cached_files(file_type="timelapse")

                    # Get the device ID from the device registry
                    hadevice = coordinator.get_ha_printer_device()
                    device_id = hadevice.id if hadevice else None

                    printer_name = coordinator.printer_display_name()

                    # Add printer information to each video entry
                    for file_info in files:
                        total_size_bytes = total_size_bytes + file_info["size"]
                        file_info.update(
                            {
                                "printer_serial": printer_info.serial,
                                "printer_device_id": device_id,
                                "printer_name": printer_name,
                                "printer_model": printer_info.device_type,  # Add printer model
                            }
                        )
                        all_videos.append(file_info)

                except Exception as e:
                    LOGGER.error(
                        f"Error getting videos for printer {printer_info.serial}: {e}"
                    )
                    continue

            # Sort by modification time (newest first)
            all_videos.sort(key=lambda x: x.get("modified", 0), reverse=True)

            # Format the response
            response_data = {
                "videos": all_videos,
                "total_videos": len(all_videos),
                "total_size_bytes": total_size_bytes,
                "total_printers": len(set(v["printer_serial"] for v in all_videos)),
                "timestamp": datetime.now().isoformat(),
            }

            if serial_filter:
                response_data["filtered_by_serial"] = serial_filter

            LOGGER.debug(
                f"Video response: {len(all_videos)} videos from {response_data['total_printers']} printers"
            )

            return web.json_response(response_data)

        except Exception as e:
            LOGGER.error(f"Error in video API: {e}")
            return web.json_response({"error": "Internal server error"}, status=500)


class FileCacheFileView(HomeAssistantView):
    """API endpoint for serving any cached file (media or raw)."""

    url = "/api/bambu_lab/file_cache/{serial}/{filepath:.*}"
    name = "api:bambu_lab:file_cache_file"
    requires_auth = True

    def __init__(self, hass: HomeAssistant):
        LOGGER.debug(f"FileCacheFileView initialized with URL: {self.url}")
        self.hass = hass

    async def get(
        self, request: web.Request, serial: str, filepath: str
    ) -> web.Response:
        try:
            # Find the coordinator for this serial
            coordinator = None
            for entry_id in self.hass.data[DOMAIN]:
                if entry_id == SERVICE_CALL_FUTURES:
                    continue
                coord = self.hass.data[DOMAIN][entry_id]
                if coord.get_model().info.serial == serial:
                    coordinator = coord
                    break
            if not coordinator:
                return web.json_response(
                    {"error": f"Printer with serial {serial} not found"}, status=404
                )

            # Get the file cache directory
            cache_dir = coordinator.get_file_cache_directory()
            if not cache_dir:
                return web.json_response(
                    {"error": "File cache not enabled"}, status=400
                )

            # Construct the full file path
            full_path = Path(cache_dir) / filepath

            # Security check: ensure the file is within the cache directory
            try:
                full_path.resolve().relative_to(Path(cache_dir).resolve())
            except ValueError:
                return web.json_response({"error": "Access denied"}, status=403)

            # Check if file exists
            if not full_path.exists() or not full_path.is_file():
                return web.json_response({"error": "File not found"}, status=404)

            content_type, _ = mimetypes.guess_type(str(full_path))
            if not content_type:
                content_type = "application/octet-stream"

            # FileResponse streams the file and honours Range requests, so the
            # cards can play cached timelapses from here (via a signed path)
            # rather than from the public /local/ URL. The cache is private,
            # so browsers may cache it but shared caches must not.
            headers = {
                "Content-Type": content_type,
                "Cache-Control": "private, max-age=3600",
                "Content-Disposition": f'attachment; filename="{os.path.basename(filepath)}"',
            }
            return web.FileResponse(full_path, headers=headers)
        except Exception as e:
            LOGGER.error(f"Error serving file: {e}")
            return web.json_response({"error": "Internal server error"}, status=500)


def _resolve_cached_print_upload_path(
    cache_root: Path, cache_path: object
) -> str | None:
    """Resolve a dashboard cache path without allowing it outside the shared cache."""
    if (
        not isinstance(cache_path, str)
        or not cache_path
        or "\\" in cache_path
        or PureWindowsPath(cache_path).drive
    ):
        return None

    relative_path = PurePosixPath(cache_path)
    if (
        relative_path.is_absolute()
        or ".." in relative_path.parts
        or len(relative_path.parts) < 3
        or relative_path.parts[1] != "prints"
    ):
        return None

    cache_root = cache_root.resolve()
    local_path = cache_root.joinpath(*relative_path.parts).resolve()
    try:
        local_path.relative_to(cache_root)
    except ValueError:
        return None

    if not local_path.is_file() or local_path.suffix.lower() != ".3mf":
        return None

    return local_path


class EnsureCacheFileAPIView(HomeAssistantView):
    """API endpoint to ensure a cache file is present on the target printer via FTP."""

    url = "/api/bambu_lab/ensure_cache_file"
    name = "api:bambu_lab:ensure_cache_file"
    requires_auth = True

    def __init__(self, hass: HomeAssistant):
        self.hass = hass

    async def post(self, request: web.Request) -> web.Response:
        try:
            data = await request.json()
            serial = data.get("serial")
            cache_path = data.get("cache_path")
            remote_path = data.get("remote_path")
            expected_size = data.get("expected_size")
            LOGGER.info(
                f"EnsureCacheFileAPIView called: serial={serial}, cache_path={cache_path}, remote_path={remote_path}, expected_size={expected_size}"
            )
            if not serial or not cache_path or not expected_size or remote_path is None:
                return web.json_response(
                    {
                        "error": "Missing required parameters: serial, cache_path, expected_size"
                    },
                    status=400,
                )
            if (
                not isinstance(remote_path, str)
                or not remote_path.startswith("/")
                or ".." in PurePosixPath(remote_path).parts
                or not remote_path.lower().endswith(".3mf")
            ):
                return web.json_response({"error": "Invalid remote path"}, status=400)

            # Find the coordinator for this serial
            coordinator = None
            for entry_id in self.hass.data[DOMAIN]:
                if entry_id == SERVICE_CALL_FUTURES:
                    continue
                coord = self.hass.data[DOMAIN][entry_id]
                if coord.get_model().info.serial == serial:
                    coordinator = coord
                    break
            if not coordinator:
                return web.json_response(
                    {"error": f"Printer with serial {serial} not found"}, status=404
                )

            model = coordinator.get_model()
            base_cache_path = Path(coordinator.get_file_cache_directory()).parent
            local_path = _resolve_cached_print_upload_path(base_cache_path, cache_path)
            if local_path is None:
                return web.json_response(
                    {"error": "Invalid cached print path"}, status=400
                )
            LOGGER.debug(
                f"EnsureCacheFileAPIView: local_path={local_path}, remote_path={remote_path}"
            )

            # Check if file exists and matches size
            present = await model.print_job.async_ftp_file_check(
                remote_path, expected_size
            )
            if present:
                return web.json_response(
                    {
                        "status": "present",
                        "detail": "File already present with expected size.",
                    }
                )
            else:
                # Now check the legacy path without <file_size>- in the fiulename and use that if we find a match.
                legacy_remote_path = Path(remote_path)
                if legacy_remote_path.name.startswith(f"{expected_size}-"):
                    legacy_remote_path = (
                        legacy_remote_path.parent
                        / legacy_remote_path.name.removeprefix(f"{expected_size}-")
                    )
                    LOGGER.debug(f"Checking legacy remote path: {legacy_remote_path}")
                    present = await model.print_job.async_ftp_file_check(
                        str(legacy_remote_path), expected_size
                    )
                    if present:
                        return web.json_response(
                            {
                                "status": "use_legacy_path",
                                "detail": str(legacy_remote_path),
                            }
                        )

            def ha_progress_callback(progress_data):
                # Schedule the event fire on the event loop thread
                self.hass.loop.call_soon_threadsafe(
                    self.hass.bus.async_fire, "bambu_upload_progress", progress_data
                )

            # If not present, upload
            uploaded = await model.print_job.async_ftp_upload_file(
                str(local_path), remote_path, progress_callback=ha_progress_callback
            )
            if uploaded:
                return web.json_response(
                    {"status": "uploaded", "detail": "File uploaded to printer."}
                )
            else:
                return web.json_response(
                    {"status": "error", "detail": "Failed to upload file to printer."},
                    status=500,
                )
        except Exception as e:
            LOGGER.error(f"Error in ensure_cache_file API: {e}")
            return web.json_response({"error": "Internal server error"}, status=500)


async def async_call_service(
    hass: HomeAssistant, service: str, data: dict, timeout: float = 15
):
    """Fire a service call at the coordinators and wait for the target printer's result.

    Each call gets its own future, keyed by an id sent with the event, so calls that overlap
    (two dashboards, a script, several clicks) don't overwrite each other's future and time out.
    """
    call_id = uuid.uuid4().hex
    event_data = {**data, "service": service, SERVICE_CALL_ID: call_id}
    future = asyncio.get_running_loop().create_future()
    futures = hass.data[DOMAIN].setdefault(SERVICE_CALL_FUTURES, {})
    futures[call_id] = future
    hass.bus.fire(SERVICE_CALL_EVENT, event_data)

    try:
        result = await asyncio.wait_for(future, timeout=timeout)
        if service in ("extrude_retract", "get_filament_data"):
            # Only report result for service calls that return a result to avoid confusion.
            if isinstance(result, (list, dict, tuple)):
                LOGGER.debug(
                    "Service call result: %s with length %d",
                    type(result).__name__,
                    len(result),
                )
            else:
                LOGGER.debug("Service call result: %s", result)
        else:
            LOGGER.debug("Service call complete.")
        return result
    except TimeoutError:
        LOGGER.error(f"Service call '{service}' timed out")
        return None
    finally:
        # The integration may have been reloaded in the meantime, so don't assume the dict is there.
        domain_data = hass.data.get(DOMAIN) or {}
        domain_data.get(SERVICE_CALL_FUTURES, {}).pop(call_id, None)


SLICER_SETTINGS_STARTUP_STAGGER_SECONDS = 20


def _slicer_settings_startup_delay(hass: HomeAssistant, entry: ConfigEntry) -> int:
    """Return this enabled printer's deterministic slicer-settings startup offset."""
    printer_entries = []
    for config_entry in hass.config_entries.async_entries(DOMAIN):
        serial = config_entry.data.get("serial")
        if config_entry.disabled_by is None and isinstance(serial, str) and serial:
            printer_entries.append((serial.casefold(), config_entry.entry_id))

    printer_entries.sort()
    for index, (_, entry_id) in enumerate(printer_entries):
        if entry_id == entry.entry_id:
            return index * SLICER_SETTINGS_STARTUP_STAGGER_SECONDS
    return 0


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Serve dashboard cards even if no printer entry will be set up."""
    if DOMAIN in config:
        hass.data[DATA_KEEP_CARDS] = config[DOMAIN].get(CONF_KEEP_CARDS, False)
        # An enabled printer already handles registration in async_setup_entry.
        enabled = hass.config_entries.async_entries(
            DOMAIN, include_ignore=False, include_disabled=False
        )
        if not any(_is_printer_entry(entry) for entry in enabled):
            await _async_update_card_registration(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up the Bambu Lab integration."""
    for config_entry in hass.config_entries.async_entries(DOMAIN):
        register_serial(config_entry.data.get("serial"))
        register_auth_token(config_entry.data.get("auth_token"))
        register_auth_token(config_entry.options.get("auth_token"))
    install_logging_filter()
    LOGGER.debug("async_setup_entry Start")

    if entry.data.get(ENTRY_TYPE) == ENTRY_TYPE_MAKERWORLD:
        cloud = BambuCloud(
            entry.data["region"],
            entry.data["email"],
            entry.data["username"],
            entry.data["auth_token"],
        )
        coordinator = create_makerworld_coordinator(hass, entry, cloud)
        hass.data.setdefault(MAKERWORLD_DATA, {})[entry.entry_id] = coordinator
        await coordinator.async_refresh()
        await hass.config_entries.async_forward_entry_setups(entry, [Platform.SENSOR])
        return True

    if entry.data.get(ENTRY_TYPE) == ENTRY_TYPE_FILAMENT_INVENTORY:
        cloud = BambuCloud(
            entry.data["region"],
            entry.data["email"],
            entry.data["username"],
            entry.data["auth_token"],
        )
        coordinator = BambuFilamentCoordinator(
            hass,
            entry=entry,
            bambu_cloud=cloud,
            interval_minutes=entry.options.get(
                OPTION_FILAMENT_INVENTORY_INTERVAL, DEFAULT_FILAMENT_INVENTORY_INTERVAL
            ),
        )
        hass.data.setdefault(FILAMENT_INVENTORY_DATA, {})[entry.entry_id] = coordinator
        await coordinator.async_refresh()
        await hass.config_entries.async_forward_entry_setups(entry, [Platform.SENSOR])
        hass.services.async_register(
            DOMAIN,
            "get_filament_inventory",
            async_get_filament_inventory,
            supports_response=SupportsResponse.ONLY,
        )
        return True

    # Do this before anything slow or that can fail, so that dashboards opened while
    # Home Assistant is starting can already load the cards.
    await _async_update_card_registration(hass)
    async_register_websocket_commands(hass)

    # Load the trusted/rejected payload processor lists before anything can raise
    # the approval repair issue for a discovered proxy.
    await create_processor_stores(hass)

    try:
        root, media_is_persistent = await hass.async_add_executor_job(
            prepare_file_cache, hass, entry.data["serial"]
        )
        hass.data[FILE_CACHE_ROOT_DATA] = root
        report_file_cache_storage(hass, root, media_is_persistent)
    except Exception as err:
        LOGGER.error(f"Failed to prepare the file cache: {err}")
    await _async_migrate_other_legacy_file_caches(hass, entry)

    coordinator = BambuDataUpdateCoordinator(
        hass,
        entry=entry,
        slicer_settings_startup_delay=_slicer_settings_startup_delay(hass, entry),
    )
    # Constructing the client doesn't read the learned filaments file, as that
    # open() would be a blocking call in the event loop (#2539). Read it here in
    # the executor instead, so the persisted names are in memory before the
    # first refresh resolves tray names from them.
    await hass.async_add_executor_job(coordinator.client.slicer_settings.learned.load)
    await coordinator.async_config_entry_first_refresh()
    # Other printers on this entry's Bambu account are offered under Discovered.
    start_account_discovery(hass, entry, coordinator)

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    coordinator.ams_heaters = async_setup_ams_heaters(hass, entry, coordinator)

    from .panda_devices import async_setup_panda_devices

    coordinator.panda_devices = async_setup_panda_devices(hass, entry, coordinator)

    # Register file cache API endpoints
    hass.http.register_view(PrintHistoryAPIView(hass))
    hass.http.register_view(VideoAPIView(hass))
    hass.http.register_view(FileCacheFileView(hass))
    hass.http.register_view(EnsureCacheFileAPIView(hass))

    async def handle_service_call(call: ServiceCall):
        LOGGER.debug(f"handle_service_call: {call.service}")
        try:
            data = normalize_service_target(
                call.data, allow_serial=call.service == "send_json"
            )
        except ValueError as e:
            LOGGER.error(f"Service call '{call.service}' rejected: {e}")
            return None
        return await async_call_service(call.hass, call.service, data)

    # Register the services with Home Assistant
    services = {
        "send_command": SupportsResponse.NONE,
        "send_json": SupportsResponse.ONLY,
        "print_project_file": SupportsResponse.NONE,
        "skip_objects": SupportsResponse.NONE,
        "move_axis": SupportsResponse.NONE,
        "unload_filament": SupportsResponse.NONE,
        "load_filament": SupportsResponse.NONE,
        "retry_load_filament": SupportsResponse.NONE,
        "done_load_filament": SupportsResponse.NONE,
        "extrude_retract": SupportsResponse.ONLY,
        "set_filament": SupportsResponse.NONE,
        "get_filament_data": SupportsResponse.ONLY,
        "read_rfid": SupportsResponse.NONE,
        "start_filament_drying": SupportsResponse.NONE,
        "stop_filament_drying": SupportsResponse.NONE,
        "force_filament_sync": SupportsResponse.NONE,
        "clear_file_cache": SupportsResponse.NONE,
        "delete_cached_file": SupportsResponse.NONE,
    }
    for command in services:
        hass.services.async_register(
            DOMAIN, command, handle_service_call, supports_response=services[command]
        )

    # Set up all platforms for this device/entry.
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Reload entry when its updated.
    # entry.async_on_unload(entry.add_update_listener(async_reload_entry))

    # Now that we've finished initialization fully, start the MQTT connection so that any necessary
    # sensor reinitialization happens entirely after the initial setup.
    await coordinator.start_mqtt()

    LOGGER.debug("async_setup_entry Complete")

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload the Bambu Lab integration."""
    LOGGER.debug("async_unload_entry")

    if entry.data.get(ENTRY_TYPE) == ENTRY_TYPE_MAKERWORLD:
        unloaded = await hass.config_entries.async_unload_platforms(
            entry, [Platform.SENSOR]
        )
        coordinator = hass.data.get(MAKERWORLD_DATA, {}).pop(entry.entry_id, None)
        if coordinator is not None:
            await coordinator.async_shutdown()
        return unloaded

    if entry.data.get(ENTRY_TYPE) == ENTRY_TYPE_FILAMENT_INVENTORY:
        unloaded = await hass.config_entries.async_unload_platforms(
            entry, [Platform.SENSOR]
        )
        if not unloaded:
            return False
        coordinator = hass.data.get(FILAMENT_INVENTORY_DATA, {}).pop(
            entry.entry_id, None
        )
        if coordinator is not None:
            await coordinator.async_shutdown()
        if not hass.data.get(FILAMENT_INVENTORY_DATA):
            hass.services.async_remove(DOMAIN, "get_filament_inventory")
        return unloaded

    coordinator: BambuDataUpdateCoordinator = hass.data[DOMAIN][entry.entry_id]

    # Stop reinitializing sensors so that it can't overlap with unloading the platforms.
    await coordinator.async_stop_reinitialize()

    # Unload the platforms
    LOGGER.debug(f"async_unload_entry: {PLATFORMS}")
    await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

    # Halt the mqtt listener thread
    await coordinator.async_disconnect()

    # Delete existing config entry
    del hass.data[DOMAIN][entry.entry_id]

    # The cards are shared by all printers and have to survive a reload.
    if entry.disabled_by and not _keep_disabled_cards(hass, entry):
        await _async_unregister_unused_cards(hass, entry)

    LOGGER.debug("async_unload_entry Done")
    return True


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Clean up after a removed config entry."""
    LOGGER.debug("async_remove_entry")
    if _is_printer_entry(entry):
        await _async_unregister_unused_cards(hass, entry)
    serial = getattr(entry, "data", {}).get("serial")
    if serial:
        issue_registry.async_delete_issue(hass, DOMAIN, account_issue_id(serial))


async def _async_migrate_other_legacy_file_caches(
    hass: HomeAssistant, entry: ConfigEntry
) -> None:
    """Move caches of printers that aren't set up out of www/ (#2432).

    Printers that are set up move their own cache, so they are skipped here. Only the
    enabled printer with the lowest serial does this, so that with several printers it
    runs once rather than from every printer's setup at the same time.
    """
    from .coordinator import migrate_other_legacy_file_caches

    root = hass.data.get(FILE_CACHE_ROOT_DATA)
    if root is None:
        return  # Preparing the file cache failed and was already logged.
    active = sorted(
        serial
        for other in hass.config_entries.async_entries(
            DOMAIN, include_ignore=False, include_disabled=False
        )
        if _is_printer_entry(other) and (serial := other.data.get("serial"))
    )
    if not active or entry.data.get("serial") != active[0]:
        return
    try:
        await hass.async_add_executor_job(
            migrate_other_legacy_file_caches, hass, root, set(active)
        )
    except Exception as err:
        LOGGER.error(f"Failed to move old file caches out of www/: {err}")


def _is_printer_entry(entry: ConfigEntry) -> bool:
    return entry.data.get(ENTRY_TYPE) not in (
        ENTRY_TYPE_MAKERWORLD,
        ENTRY_TYPE_FILAMENT_INVENTORY,
    )


def _wants_cards(entry: ConfigEntry) -> bool:
    """Whether this entry asks for the cards. They are shared by all printers."""
    return _is_printer_entry(entry) and entry.options.get("register_cards", True)


def _keep_disabled_cards(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """An explicit opt-out on the printer always wins."""
    return hass.data.get(DATA_KEEP_CARDS, False) and _wants_cards(entry)


async def _async_update_card_registration(hass: HomeAssistant) -> None:
    """Register the cards while any participating printer wants them, otherwise remove them.

    Without the removal, turning the option off would leave the resource behind and
    every dashboard would keep downloading the cards (#2174).
    """
    entries = hass.config_entries.async_entries(
        DOMAIN,
        include_ignore=False,
        include_disabled=hass.data.get(DATA_KEEP_CARDS, False),
    )
    if any(_wants_cards(other) for other in entries):
        await BambuLabCardRegistration(hass).async_register()
        return
    try:
        await BambuLabCardRegistration(hass).async_unregister()
    except Exception:
        # The printer works without the cards, so don't fail its setup over this.
        LOGGER.exception("Failed to remove the Bambu Lab cards")


async def _async_unregister_unused_cards(
    hass: HomeAssistant, entry: ConfigEntry
) -> None:
    """Remove the cards unless another printer still wants them."""
    entries = hass.config_entries.async_entries(
        DOMAIN,
        include_ignore=False,
        include_disabled=hass.data.get(DATA_KEEP_CARDS, False),
    )
    if any(
        other.entry_id != entry.entry_id and _wants_cards(other) for other in entries
    ):
        return
    await BambuLabCardRegistration(hass).async_unregister()


async def async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload the config entry when it changed."""
    LOGGER.debug("async_reload_entry")
    await async_unload_entry(hass, entry)
    await async_setup_entry(hass, entry)


# Map swaptek keys back to the canonical description keys.
_SWAPTEK_LEGACY_TO_CANONICAL = {
    "part_fan": "cooling_fan",
    "right_aux_fan": "aux_fan",
    "left_aux_fan": "secondary_aux_fan",
    "part_fan_speed": "cooling_fan_speed",
    "right_aux_fan_speed": "aux_fan_speed",
    "left_aux_fan_speed": "secondary_aux_fan_speed",
    "exhaust_fan": "chamber_fan",
    "exhaust_fan_speed": "chamber_fan_speed",
    "h3c_chamber_fan": "ams3h_chamber_fan",
    "h3c_chamber_fan_speed": "ams3h_chamber_fan_speed",
}

# Entities that now default to disabled. Existing users who still have them
# enabled get them disabled once on upgrade.
_DISABLED_BY_DEFAULT_KEYS = {
    "gcode_file",
    "gcode_file_downloaded",
}


async def async_migrate_entry(hass, config_entry: ConfigEntry):
    """Migrate old entry."""
    LOGGER.debug(f"async_migrate_entry {config_entry.version}")
    if config_entry.version > CONFIG_VERSION:
        # This means the user has downgraded from a future version
        return False

    if config_entry.version == CONFIG_VERSION:
        # This means the major version still matches. We don't currently use minor versions.
        return True

    LOGGER.debug("config_entry migration from version %s", config_entry.version)

    if config_entry.version == 1:
        old_data = {**config_entry.data}
        LOGGER.debug(f"OLD DATA: {async_redact_data(old_data, TO_REDACT)}")

        # v1 data had just these entries:
        # "device_type": self.config_data["device_type"],
        # "serial": self.config_data["serial"],
        # "host": "us.mqtt.bambulab.com" / Local IP address
        # "username": username,
        # "access_code": authToken / access_code depending if local mqtt or not

        data = {"device_type": old_data["device_type"], "serial": old_data["serial"]}
        options = {
            "region": "",
            "email": "",
            "username": old_data["username"]
            if (old_data.get("username", "bblp") != "bblp")
            else "",
            "name": old_data["device_type"],  # Default device name to model name
            "host": old_data["host"]
            if (old_data["host"] != "us.mqtt.bambulab.com")
            else "",
            "local_mqtt": (old_data["host"] != "us.mqtt.bambulab.com"),
            "auth_token": old_data["access_code"]
            if (old_data["host"] == "us.mqtt.bambulab.com")
            else "",
            "access_code": old_data["access_code"]
            if (old_data["host"] != "us.mqtt.bambulab.com")
            else "",
        }

        hass.config_entries.async_update_entry(
            config_entry, data=data, options=options, version=2
        )
        LOGGER.debug("Migration to version %s successful", config_entry.version)

    if config_entry.version == 2:
        if not _is_printer_entry(config_entry):
            hass.config_entries.async_update_entry(config_entry, version=4)
            LOGGER.debug("Migration to version %s successful", config_entry.version)
            return True

        printer_type = config_entry.data["device_type"]
        serial = config_entry.data["serial"]

        # v3: fan entity unique_ids use the canonical description keys on every printer.
        # Only swaptek printers had remapped unique_ids, everyone else (including the X2D,
        # whose override was display-only) is already canonical and needs no registry changes.
        # Account-level entries (MakerWorld, filament inventory) have no printer data to migrate.
        if printer_type in SWAPTEK_TOOL_COUNT:
            id_map = {
                f"{serial}_{old}": f"{serial}_{new}"
                for old, new in _SWAPTEK_LEGACY_TO_CANONICAL.items()
            }
            registry = er.async_get(hass)

            @callback
            def _migrate(reg_entry: er.RegistryEntry) -> dict[str, str] | None:
                new_uid = id_map.get(reg_entry.unique_id)
                if new_uid is None:
                    return None
                if registry.async_get_entity_id(
                    reg_entry.domain, reg_entry.platform, new_uid
                ):
                    # A canonical entity already exists (e.g. created by a dev
                    # build); drop the stale legacy one rather than collide.
                    registry.async_remove(reg_entry.entity_id)
                    return None
                LOGGER.debug(
                    "Migrating %s unique_id %s -> %s",
                    reg_entry.entity_id,
                    reg_entry.unique_id,
                    new_uid,
                )
                return {"new_unique_id": new_uid}

            await er.async_migrate_entries(hass, config_entry.entry_id, _migrate)

        # Disable entities that are now disabled by default, but only if the
        # user still has them enabled (disabled_by is None). Entities the user
        # or integration already disabled are left alone.
        options = dict(getattr(config_entry, "options", {}))
        enable_download_latest_timelapse = (
            bool(options["enable_download_latest_timelapse"])
            if "enable_download_latest_timelapse" in options
            else bool(options["download_latest_timelapse_enabled"])
            if "download_latest_timelapse_enabled" in options
            else int(options.get("timelapse_cache_count", 0)) != 0
        )
        options["enable_download_latest_timelapse"] = enable_download_latest_timelapse
        options.setdefault(
            "enable_automatic_timelapse_cleanup",
            int(options.get("timelapse_cache_count", 0)) > 0,
        )
        options.pop("download_latest_timelapse_enabled", None)
        disabled_keys = set(_DISABLED_BY_DEFAULT_KEYS)
        if not enable_download_latest_timelapse:
            disabled_keys.add("last_timelapse")
        disable_ids = {f"{serial}_{key}" for key in disabled_keys}

        @callback
        def _disable_if_enabled(reg_entry: er.RegistryEntry) -> dict[str, Any] | None:
            if reg_entry.unique_id not in disable_ids:
                return None
            if reg_entry.disabled_by is not None:
                return None
            LOGGER.debug("Disabling %s on upgrade", reg_entry.entity_id)
            return {"disabled_by": er.RegistryEntryDisabler.INTEGRATION}

        await er.async_migrate_entries(hass, config_entry.entry_id, _disable_if_enabled)

        hass.config_entries.async_update_entry(config_entry, options=options, version=3)
        LOGGER.debug("Migration to version %s successful", config_entry.version)

    if config_entry.version == 3:
        options = dict(getattr(config_entry, "options", {}))
        if "enable_download_latest_timelapse" not in options:
            options["enable_download_latest_timelapse"] = bool(
                options.get(
                    "download_latest_timelapse_enabled",
                    int(options.get("timelapse_cache_count", 0)) != 0,
                )
            )
        options.setdefault(
            "enable_automatic_timelapse_cleanup",
            int(options.get("timelapse_cache_count", 0)) > 0,
        )
        options.pop("download_latest_timelapse_enabled", None)
        hass.config_entries.async_update_entry(config_entry, options=options, version=4)
        LOGGER.debug("Migration to version %s successful", config_entry.version)

    # When adding the next version, structure is as:
    # if config_entry.version == 4:
    # not elif so that each upgrade step runs serially to upgrade from 1 to 2 to 3 to 4.

    return True
