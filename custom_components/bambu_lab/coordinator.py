from __future__ import annotations

import asyncio
import copy
import json
import os
import re
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import device_registry, entity_registry, issue_registry
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .const import (
    BRAND,
    CLEAR_FILE_CACHE_ALL,
    CLEAR_FILE_CACHE_PRINTS,
    CLEAR_FILE_CACHE_TIMELAPSE,
    CLEAR_FILE_CACHE_TYPES,
    DOMAIN,
    FILAMENT_DATA,
    FILAMENT_INVENTORY_DATA,
    LOGGER,
    LOGGERFORHA,
    OPTION_NAME,
    PLATFORMS,
    PROCESS_PAYLOAD_SERVICE,
    PROCESS_PAYLOAD_TIMEOUT,
    SERVICE_CALL_EVENT,
    SERVICE_CALL_FUTURES,
    SERVICE_CALL_ID,
    Options,
)
from .file_cache import cache_root, legacy_cache_dir, migrate_legacy_cache
from .makerworld import remove_legacy_makerworld_device
from .pybambu import BambuClient
from .pybambu.bambu_cloud import BambuCloud
from .pybambu.commands import (
    AMS_FILAMENT_DRYING_TEMPLATE,
    AMS_FILAMENT_SETTING_TEMPLATE,
    AMS_READ_RFID_GCODE,
    AMS_READ_RFID_TEMPLATE,
    DONE_LOAD_FILAMENT_TEMPLATE,
    EXTRUDER_GCODE,
    HOME_GCODE,
    MOVE_AXIS_GCODE,
    RETRY_LOAD_FILAMENT_TEMPLATE,
    SEND_GCODE_TEMPLATE,
    SKIP_OBJECTS_TEMPLATE,
    SWITCH_AMS_TEMPLATE,
)
from .pybambu.const import (
    AMS_MODELS,
    AMS_MODELS_AND_EXTERNAL_SPOOL,
    AMS_PLACEHOLDER_SERIALS,
    LASER_ENGRAVERS,
    Features,
)
from .pybambu.utils import (
    ams_tray_number_from_unique_id,
    build_print_project_file_command,
)

# Seconds before a new address the printer announced, but that didn't answer, is tried again.
# The printer announces itself every few seconds.
ADDRESS_RETRY_INTERVAL = 300
# How long unloading the integration waits for a reinitialization pass to stop, in seconds.
REINITIALIZE_STOP_TIMEOUT = 30

# hass.data key for the file cache root chosen at setup, shared by all printers.
FILE_CACHE_ROOT_DATA = f"{DOMAIN}_file_cache_root"
FILE_CACHE_NOT_PERSISTENT_ISSUE = "file_cache_not_persistent"


def file_cache_dir(hass: HomeAssistant, serial: str) -> Path:
    """The file cache directory for a printer, as chosen by prepare_file_cache at setup."""
    root = hass.data.get(FILE_CACHE_ROOT_DATA)
    if root is None:
        root = cache_root(hass.config.media_dirs.get("local"), hass.config.config_dir)
    return root / serial


def prepare_file_cache(hass: HomeAssistant, serial: str) -> tuple[Path, bool]:
    """Pick the cache root and move a printer's cache there. Blocking: run in the executor.

    The cache goes in the local media dir unless that is not on persistent storage (a
    container whose media folder is not a mounted volume), in which case it stays under
    <config>/media. Returns the cache root and whether the media dir is persistent.
    """
    from .file_cache import (
        fallback_cache_root,
        media_dir_is_persistent,
        move_cache_dir,
        resolve_cache_root,
    )

    media_dir = hass.config.media_dirs.get("local")
    config_dir = hass.config.config_dir
    persistent = media_dir_is_persistent(media_dir, config_dir)
    root = resolve_cache_root(media_dir, config_dir, persistent)
    migrate_legacy_cache(legacy_cache_dir(config_dir, serial), root / serial)
    if persistent:
        # The media dir has been mounted since the cache was put in the fallback.
        move_cache_dir(fallback_cache_root(config_dir) / serial, root / serial)
    else:
        # Earlier 3.0 betas put it in the non-persistent media dir; keep it before it is lost.
        move_cache_dir(cache_root(media_dir, config_dir) / serial, root / serial)
    return root, persistent


def report_file_cache_storage(
    hass: HomeAssistant, root: Path, media_is_persistent: bool
) -> None:
    """Raise a repair issue while the media dir is not persistent, and clear it once it is."""
    if media_is_persistent:
        issue_registry.async_delete_issue(hass, DOMAIN, FILE_CACHE_NOT_PERSISTENT_ISSUE)
        return
    media_dir = hass.config.media_dirs.get("local") or str(
        Path(hass.config.config_dir) / "media"
    )
    LOGGER.warning(
        f"The media folder '{media_dir}' is not on persistent storage and would be lost when "
        f"the container is updated, so the Bambu Lab file cache is kept in '{root}' instead."
    )
    issue_registry.async_create_issue(
        hass,
        DOMAIN,
        FILE_CACHE_NOT_PERSISTENT_ISSUE,
        is_fixable=False,
        severity=issue_registry.IssueSeverity.WARNING,
        translation_key=FILE_CACHE_NOT_PERSISTENT_ISSUE,
        translation_placeholders={"media_dir": media_dir, "cache_dir": str(root)},
    )


def migrate_other_legacy_file_caches(
    hass: HomeAssistant, root: Path, skip: set[str]
) -> None:
    """Move caches of printers that are not set up out of www/ into root.

    Blocking: run in the executor.
    """
    from .file_cache import legacy_cache_root, migrate_other_legacy_caches

    migrate_other_legacy_caches(legacy_cache_root(hass.config.config_dir), root, skip)


def _valid_answers(result) -> list[dict]:
    """The well-formed answer dicts in a processor's response, in order.

    A response carries "payloads": a list of answer dicts. A "modified" or "added"
    answer carries a JSON string payload under "payload"; an "added" answer also
    carries "to_printer", a bool saying which way it goes, since a payload a processor
    adds to a report may well have to go to the printer. "unchanged" is the payload
    the processor saw, carried under nothing. Anything else - an unknown kind,
    malformed text - is dropped one answer at a time, with an error.
    """
    answers = (result or {}).get("payloads")
    if not isinstance(answers, list):
        return []
    valid = []
    for answer in answers:
        if not isinstance(answer, dict):
            continue
        kind = answer.get("kind")
        if kind not in ("modified", "added", "unchanged"):
            LOGGER.error(f"Payload processor returned an unknown answer (kind {kind})")
            continue
        if kind == "unchanged":
            valid.append(answer)
            continue
        if kind == "added" and not isinstance(answer.get("to_printer"), bool):
            LOGGER.error(
                f"Payload processor returned an {kind} answer without to_printer"
            )
            continue
        text = answer.get("payload")
        if not isinstance(text, str):
            LOGGER.error(f"Payload processor returned a {kind} answer without text")
            continue
        try:
            json.loads(text)
        except ValueError:
            LOGGER.error("Payload processor returned something that is not JSON")
            continue
        valid.append(answer)
    return valid


class BambuDataUpdateCoordinator(DataUpdateCoordinator):
    hass: HomeAssistant
    _updatedDevice: bool
    latest_usage_hours: float

    def __init__(
        self,
        hass,
        *,
        entry: ConfigEntry,
        slicer_settings_startup_delay: float = 0,
    ) -> None:
        from homeassistant.helpers.storage import STORAGE_DIR

        from .const import LEARNED_FILAMENTS_STORAGE_FILE

        self._hass = hass
        self._entry = entry
        # Clients for BIQU Panda devices linked in the options, by kind (see panda_devices.py).
        self.panda_devices = {}
        LOGGER.debug(f"ConfigEntry.Id: {entry.entry_id}")

        self.latest_usage_hours = float(entry.options.get("usage_hours", 0))
        config = entry.data.copy()
        config.update(entry.options.items())
        config["user_language"] = hass.config.language
        config["file_cache_path"] = self.get_file_cache_directory(config["serial"])
        config["custom_filament_store_path"] = hass.config.path(
            STORAGE_DIR, LEARNED_FILAMENTS_STORAGE_FILE
        )
        config["slicer_settings_startup_delay"] = slicer_settings_startup_delay
        # The 'download_gcode' model config setting mirrors whether the gcode file
        # sensor entity is enabled in the entity registry.
        config["download_gcode"] = self._gcode_file_entity_enabled(config["serial"])
        self.client = BambuClient(config)
        # The last payload processor failure logged, so a repeating failure isn't logged per payload.
        self._last_rewrite_error: str | None = None
        # Cached domains offering the bambu_lab_process_mqtt_payload service, refreshed
        # at startup and on service_registered/service_removed, see _discover_payload_processors.
        self._payload_processor_domains: list[str] = []
        self.client.set_json_proxy(self._rewrite_payload)
        remove_legacy_makerworld_device(hass, entry)
        remove_legacy_filament_inventory_entity(hass, entry)

        self._updatedDevice = False
        self._shutdown = False
        self._disconnected = False
        # Whether the control entities have been set up from the printer's data.
        self._controls_set_up = False
        # Reinitialization passes must not overlap, see _request_reinitialize.
        self._reinitialize_requested = False
        self._reinitialize_lock = asyncio.Lock()
        # Guards the access denied recovery so one failure episode triggers at most one
        # cloud lookup. Reset once the printer connects successfully again.
        self._access_denied_handled = False
        # While the printer can't be reached, its LAN announcements are watched for a new address.
        self._listening_for_printer = False
        self._announcement_listener = None
        self._address_check_running = False
        self._failed_address = None
        self._hms_error_codes: set[str] = set()
        self._pending_hms_errors: list[dict[str, str]] = []
        self.data = self.get_model()
        self._eventloop = asyncio.get_running_loop()
        # Pass LOGGERFORHA logger into HA as otherwise it generates a debug output line every single time we tell it we have an update
        # which fills the logs and makes the useful logging data less accessible.
        super().__init__(hass, LOGGERFORHA, name=DOMAIN)

        self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, self._async_shutdown)
        self._service_call_listener = self.hass.bus.async_listen(
            SERVICE_CALL_EVENT, self._handle_service_call_event
        )
        self._discover_payload_processors()
        self.hass.bus.async_listen(
            "service_registered", self._handle_service_registered
        )
        self.hass.bus.async_listen("service_removed", self._handle_service_removed)

    @callback
    def _discover_payload_processors(self) -> None:
        """Cache the domains offering the payload processor service, sorted by domain."""
        try:
            services = self.hass.services.async_services()
        except Exception as err:
            self._log_rewrite_error(f"Payload processor discovery failed: {err}")
            return
        self._payload_processor_domains = sorted(
            domain
            for domain, domain_services in services.items()
            if PROCESS_PAYLOAD_SERVICE in domain_services
        )

    @callback
    def _handle_service_registered(self, event: Event) -> None:
        """Add a domain to the cached processors when it registers the service."""
        if (
            event.data.get("service") == PROCESS_PAYLOAD_SERVICE
            and event.data.get("domain") not in self._payload_processor_domains
        ):
            self._payload_processor_domains.append(event.data["domain"])
            self._payload_processor_domains.sort()

    @callback
    def _handle_service_removed(self, event: Event) -> None:
        """Drop a domain from the cached processors when it unregisters the service."""
        if (
            event.data.get("service") == PROCESS_PAYLOAD_SERVICE
            and event.data.get("domain") in self._payload_processor_domains
        ):
            self._payload_processor_domains.remove(event.data["domain"])

    def _rewrite_payload(self, payload: str, to_printer: bool) -> None:
        """Offer a JSON payload to the registered payload processors, serially.

        Runs on paho's network threads, so each processor's service call is pushed onto the
        event loop and awaited with its own timeout: a slow or unhappy processor must never
        stall MQTT traffic. Processors are called in domain order; see
        _process_with_processors for what each one sees and what happens to its
        answers. When no processor has an answer - none registered, unhappy, slow, or
        declining - the coordinator sends the original payload to the client itself.

        Only the original payload and the modified version of it travel down the
        chain: a processor's "added" answer never reaches the other processors.
        """
        if not self._payload_processor_domains:
            self._deliver_text(payload, to_printer)
            return

        # The payload in flight.
        current = payload
        # Added answers a processor produced; delivered at the end, they are never
        # offered to the remaining processors.
        extras: list[tuple[str, bool]] = []
        for domain in self._payload_processor_domains:
            outcome = self._process_with_processors(domain, current, to_printer, extras)
            if outcome is None:
                # The payload was passed straight to the client (a processor failed
                # or timed out); the chain ends here.
                break
            current = outcome
        else:
            self._deliver_text(current, to_printer)
        for text, direction in extras:
            self._deliver_text(text, direction)

    def _process_with_processors(
        self, domain: str, payload: str, to_printer: bool, extras
    ):
        """Offer the payload to one processor.

        Returns the payload for the chain to continue with; a failed or timing-out
        processor delivers the payload it was offered to the client itself and
        returns None, ending the chain. "Added" answers are collected into extras
        for the coordinator to deliver: they never travel down the chain to the
        other processors. Processors are called with the printer's serial so a service
        serving several printers can tell whose payload it is.
        """

        async def call_processor():
            """Call the processor on the event loop, describing any failure there.

            The failure is turned into a string on this thread because Home Assistant
            exceptions translate their message lazily, which only works on the thread
            the loop runs on. The MQTT thread that waits on the future must not format
            the exception itself.
            """
            try:
                return await self.hass.services.async_call(
                    domain,
                    PROCESS_PAYLOAD_SERVICE,
                    {
                        "serial": self.client._serial,
                        "to_printer": to_printer,
                        "payload": payload,
                    },
                    blocking=True,
                    return_response=True,
                )
            except Exception as e:
                return f"ERROR: {type(e).__name__}: {e}"

        future = asyncio.run_coroutine_threadsafe(
            call_processor(),
            self.hass.loop,
        )
        try:
            result = future.result(timeout=PROCESS_PAYLOAD_TIMEOUT)
        except TimeoutError:
            future.cancel()
            self._log_rewrite_error(
                f"Payload processor {domain} did not answer within "
                f"{PROCESS_PAYLOAD_TIMEOUT} seconds; sending the original payload."
            )
            self._deliver_text(payload, to_printer)
            return None
        if isinstance(result, str) and result.startswith("ERROR:"):
            self._log_rewrite_error(
                f"Payload processor {domain} failed, sending the original: {result}"
            )
            self._deliver_text(payload, to_printer)
            return None

        for answer in _valid_answers(result):
            kind = answer["kind"]
            if kind == "added":
                # Added alongside the payload the processor saw, and in whichever
                # direction the processor wants: it need not match the payload it was
                # offered, so a processor answering a report can add a command for the
                # printer.
                extras.append((answer["payload"], answer["to_printer"]))
            elif kind == "modified":
                # The version the chain continues with.
                payload = answer["payload"]
            # "unchanged": the payload stays as the chain has it.
        return payload

    def _deliver_text(self, payload: str, to_printer: bool) -> None:
        """Deliver a payload to the client: to the printer, or as if the printer sent it."""
        if to_printer:
            self.client.publish_to_printer(payload)
        else:
            self.client.handle_received(
                SimpleNamespace(
                    payload=payload.encode(),
                    topic=f"device/{self.client._serial}/report",
                )
            )

    def _log_rewrite_error(self, message: str) -> None:
        """Log a payload processor failure, but not one that just repeats the previous one.

        Called on paho's network threads. Only a message that differs from the last one logged
        is logged, so a persistently failing processor doesn't log a line per payload, while an
        error that changes - and one that changes back - is logged again.
        """
        if message != self._last_rewrite_error:
            self._last_rewrite_error = message
            LOGGER.error(message)

    async def _async_shutdown(self, event: Event) -> None:
        """Call when Home Assistant is stopping."""
        LOGGER.debug("HOME ASSISTANT IS SHUTTING DOWN")
        await self.async_disconnect()

    def _gcode_file_entity_enabled(self, serial: str) -> bool:
        """Whether the gcode file sensor entity is enabled in the entity registry.

        False until the entity exists (a fresh install hasn't set up its platforms
        yet), True once the user has it enabled.
        """
        entity_reg = er.async_get(self._hass)
        entity_id = entity_reg.async_get_entity_id(
            "sensor", DOMAIN, f"{serial}_gcode_file"
        )
        return entity_id is not None and not entity_reg.async_get(entity_id).disabled

    def event_handler(self, event: str):
        if self._shutdown:
            # Handle race conditions when the integration is being deleted by re-registering and existing device.
            return

        # The callback comes in on the MQTT thread. Need to jump to the HA main thread to guarantee thread safety.
        self._eventloop.call_soon_threadsafe(self.event_handler_internal, event)

    def event_handler_internal(self, event: str):
        if self._shutdown:
            # Handle race conditions when the integration is being deleted by re-registering and existing device.
            return

        if event == "event_printer_bambu_authentication_failed":
            self._report_authentication_issue()

        elif event == "event_printer_bambu_authentication_succeeded":
            # A later successful cloud call means the token is fine again - clear any stale repair.
            issue_registry.async_delete_issue(
                hass=self._hass,
                domain=DOMAIN,
                issue_id=f"authentication_failed_{self.get_model().info.serial}",
            )

        elif event == "event_printer_access_denied":
            self._hass.async_create_task(self._async_handle_access_denied())

        elif event == "event_printer_unreachable":
            self._start_listening_for_printer()

        elif event == "event_printer_no_external_storage":
            self._report_no_external_storage_issue()

        elif event == "event_printer_live_view_disabled":
            self._report_live_view_disabled_issue()

        elif event == "event_printer_live_view_enabled":
            self._clear_live_view_disabled_issue()
            # The image thread keeps retrying while live view is off. This only matters if it
            # isn't running at all, and is a no-op for RTSP printers.
            self.client.start_camera()

        elif event == "event_printer_mqtt_encryption_enabled":
            self._handle_encryption_enabled()

        elif event == "event_printer_mqtt_encryption_disabled":
            self._handle_encryption_disabled()

        elif event == "event_printer_ready":
            # A successful connection ends any access denied episode.
            self._access_denied_handled = False
            self._stop_listening_for_printer()
            self._controls_set_up = True
            self._printer_ready()

        elif event == "event_light_update":
            self._update_data()

        elif event == "event_speed_update":
            self._update_data()

        elif event == "event_printer_data_update":
            self._update_data()

            # Check is usage hours change and persist to config entry if it did.
            if self.latest_usage_hours != self.get_model().info.usage_hours:
                self.latest_usage_hours = self.get_model().info.usage_hours
                LOGGER.debug(
                    f"OVERWRITING USAGE_HOURS WITH : {self.latest_usage_hours}"
                )
                options = dict(self.config_entry.options)
                options["usage_hours"] = self.latest_usage_hours
                self._hass.config_entries.async_update_entry(
                    entry=self.config_entry,
                    title=self.get_model().info.serial,
                    data=self.config_entry.data,
                    options=options,
                )

        elif event == "event_printer_name_update":
            self._update_printer_name()

        # Image updates are dispatched directly to the affected image entity instead of
        # refreshing the full entity set - chamber images arrive at up to a couple of
        # frames per second and a full refresh per frame is needlessly expensive.
        elif event == "event_printer_chamber_image_update":
            if self.get_option_enabled(Options.IMAGECAMERA):
                async_dispatcher_send(self._hass, self.image_update_signal("chamber"))

        elif event == "event_printer_cover_image_update":
            async_dispatcher_send(self._hass, self.image_update_signal("cover"))

        elif event == "event_printer_pick_image_update":
            async_dispatcher_send(self._hass, self.image_update_signal("pick"))

        elif event == "event_printer_missing_sdcard":
            self.PublishDeviceTriggerEvent(event)

        elif event == "event_printer_error":
            self._update_printer_error()

        elif event == "event_print_error":
            self._update_print_error()

        elif event == "event_timelapse_downloaded":
            self._update_data()
            self._publish_timelapse_downloaded()

        elif event == "event_active_tray_changed":
            self._publish_active_tray_changed()

        elif event == "event_print_layer_changed":
            # Refresh the sensors first so automations see the new layer on them too.
            self._update_data()
            print_job = self.get_model().print_job
            self.PublishDeviceTriggerEvent(
                event,
                layer=print_job.current_layer,
                total_layers=print_job.total_layers,
            )

        # event_print_started
        # event_print_finished
        # event_print_canceled
        # event_print_failed
        # event_print_paused
        elif "event_print_" in event:
            self.PublishDeviceTriggerEvent(event)

    async def listen(self):
        LOGGER.debug("Starting listen()")
        await self.client.connect(callback=self.event_handler)

    async def start_mqtt(self) -> None:
        """Use MQTT for updates."""
        LOGGER.debug("Starting MQTT")
        asyncio.create_task(self.listen())

    async def async_disconnect(self) -> None:
        """Halt the MQTT listener thread."""
        if self._disconnected:
            # Home Assistant stopping after the entry was already unloaded.
            return
        self._disconnected = True
        self._shutdown = True

        # Remove event listeners
        self._service_call_listener()
        self._stop_listening_for_printer()

        # Disconnecting waits for the client's threads to stop, which can take several
        # seconds, so keep it off the event loop.
        await self.hass.async_add_executor_job(self.client.disconnect)

    async def _publish(self, msg):
        return self.client.publish(msg)

    def _is_service_call_for_me(self, data: dict):
        # The send_json service also accepts the printer's serial, for scripts that name
        # printers by serial instead of by device id. A serial that isn't this printer's
        # is a silent no-op: every printer sees the call, and none of the others should
        # complain about it.
        serial = data.get("serial")
        if isinstance(serial, str) and serial:
            return serial == self.client._serial

        dev_reg = device_registry.async_get(self._hass)
        hadevice = self.get_ha_printer_device()
        if hadevice is None:
            # This printer isn't registered yet so the call can't be for it.
            return False

        device_id = data.get("device_id")
        entity_id = data.get("entity_id")
        if device_id is None and entity_id is None:
            LOGGER.error(
                f"Invalid data payload, neither device_id or entity_id provided: {data}"
            )
            return False

        if device_id is not None:
            if entity_id is not None:
                LOGGER.error(
                    "Either a device_id or an entity_id must be provided for a service call, not both."
                )
                return False

            if device_id == hadevice.id:
                return True
            ams_device = dev_reg.async_get(device_id)
            if ams_device is None:
                return False
            via_device_id = ams_device.via_device_id
            if via_device_id is not None and (via_device_id == hadevice.id):
                return True
            return False

        # Next test if an entity_id is specified and if so, get it's device_id, check if it matches
        if entity_id is not None:
            entity_device = self._get_device_from_entity(entity_id)
            if entity_device is None:
                LOGGER.error("Unable to find device from entity")
                return False
            if entity_device.id == hadevice.id:
                return True

            # Next test if a via_device_id is specified and if so, check if it matches
            via_device_id = entity_device.via_device_id
            if via_device_id == hadevice.id:
                return True

        return False

    def _get_device_from_entity(self, entity_id):
        """Get the device associated with a given entity_id."""
        er = entity_registry.async_get(self._hass)
        entity_entry = er.async_get(entity_id)

        if not entity_entry or not entity_entry.device_id:
            return None  # No associated device

        dr = device_registry.async_get(self._hass)
        device_entry = dr.async_get(entity_entry.device_id)

        return device_entry  # Returns a DeviceEntry object or None

    async def _handle_service_call_event(self, event: Event) -> Any:
        from homeassistant.exceptions import HomeAssistantError

        data = event.data
        # handle_service_call waits on this future, so every path that handles the call must
        # resolve it. Otherwise the caller only ever sees "Service call timed out".
        try:
            is_for_me = self._is_service_call_for_me(data)
        except Exception:
            # Every printer sees the call. Resolving its future 2 could discard the
            # result from the printer this call was actually meant for.
            LOGGER.exception(
                f"Unable to determine the target of service call '{data.get('service')}'"
            )
            return
        if not is_for_me:
            # Call is not for this instance.
            return

        try:
            if data.get("service") in ("clear_file_cache", "delete_cached_file"):
                # Cache deletion is local and is not blocked by MQTT encryption.
                if data.get("service") == "clear_file_cache":
                    result = await self._service_call_clear_file_cache(data)
                else:
                    result = await self._service_call_delete_cached_file(data)
            else:
                result = self._run_service_call(data)
        except HomeAssistantError as err:
            # A reason the user can act on: pass it back so the action shows it in the UI.
            result = err
        except Exception:
            LOGGER.exception(f"Service call '{data.get('service')}' failed")
            result = False

        futures = self._hass.data[DOMAIN].get(SERVICE_CALL_FUTURES) or {}
        future = futures.get(data.get(SERVICE_CALL_ID))
        if future is None:
            # The caller already timed out, or the integration was reloaded meanwhile.
            LOGGER.error(f"No pending service call for '{data.get('service')}'")
            return
        if future.done():
            return
        if isinstance(result, HomeAssistantError):
            future.set_exception(result)
        else:
            future.set_result(False if result is None else result)

    def _run_service_call(self, data: dict) -> Any:
        service_call_name = data["service"]
        write_action = True
        if service_call_name in ("get_filament_data", "force_filament_sync"):
            write_action = False

        if write_action:
            if self.get_model().info.device_type in LASER_ENGRAVERS:
                # Support for the R1 laser is read-only for now (#2552).
                LOGGER.error(
                    f"Service call '{service_call_name}' is not supported on a laser. Its support is read-only."
                )
                return False
            if self.get_model().print_fun.mqtt_signature_required:
                LOGGER.error(
                    "Printer firmware requires mqtt encryption. All control actions are blocked."
                )
                self._report_encryption_enabled_issue(True)
                return False

        result = None
        match service_call_name:
            case "skip_objects":
                result = self._service_call_skip_objects(data)
            case "move_axis":
                result = self._service_call_move_axis(data)
            case "extrude_retract":
                result = self._service_call_extrude_retract(data)
            case "load_filament":
                result = self._service_call_load_filament(data)
            case "retry_load_filament":
                result = self._service_call_retry_load_filament(data)
            case "done_load_filament":
                result = self._service_call_done_load_filament(data)
            case "unload_filament":
                result = self._service_call_unload_filament(data)
            case "set_filament":
                result = self._service_call_set_filament(data)
            case "get_filament_data":
                result = self._service_call_get_filament_data(data)
            case "force_filament_sync":
                result = self._service_call_force_filament_sync(data)
            case "read_rfid":
                result = self._service_call_read_rfid(data)
            case "print_project_file":
                result = self._service_call_print_project_file(data)
            case "send_command":
                result = self._service_call_send_gcode(data)
            case "send_json":
                result = self._service_call_send_json(data)
            case "start_filament_drying":
                result = self._service_call_filament_drying(data)
            case "stop_filament_drying":
                result = self._service_call_filament_drying(data)
            case _:
                LOGGER.error(f"Unknown service call: {data}")

        return result

    async def _service_call_clear_file_cache(self, data: dict) -> bool:
        file_type = data.get("file_type", CLEAR_FILE_CACHE_ALL)
        if file_type not in CLEAR_FILE_CACHE_TYPES:
            LOGGER.error(
                f"clear_file_cache: invalid file_type '{file_type}'. "
                f"Expected one of {', '.join(CLEAR_FILE_CACHE_TYPES)}."
            )
            return False

        print_job = self.get_model().print_job
        if file_type in (CLEAR_FILE_CACHE_PRINTS, CLEAR_FILE_CACHE_ALL):
            await print_job.async_clear_print_history_files()
        if file_type in (CLEAR_FILE_CACHE_TIMELAPSE, CLEAR_FILE_CACHE_ALL):
            await print_job.async_clear_timelapse_files()
        return True

    async def _service_call_delete_cached_file(self, data: dict) -> bool:
        relative_path = data.get("path")
        if not isinstance(relative_path, str) or not relative_path:
            LOGGER.error("delete_cached_file: missing required path")
            return False

        result = await self.delete_cached_file(relative_path)
        if not result["success"]:
            LOGGER.warning(
                "delete_cached_file: could not delete '%s': %s",
                relative_path,
                result["error"],
            )
        return result["success"]

    def _service_call_skip_objects(self, data: dict):
        # All command templates are deep-copied before mutation - filling in the shared
        # global corrupts concurrent service calls and later reuses of the template.
        command = copy.deepcopy(SKIP_OBJECTS_TEMPLATE)
        objects = data.get("objects")

        # normalize to list[int]
        try:
            # Normalize objects into a list of strings
            if isinstance(objects, int):
                parts = [str(objects)]
            elif isinstance(objects, str):
                text = objects.strip()
                if text.startswith("[") and text.endswith("]"):
                    text = text[1:-1].strip()
                parts = [p.strip() for p in text.split(",")]
            elif isinstance(objects, (list, tuple)):
                parts = [str(x).strip() for x in objects]
            else:
                raise ValueError()

            # Step 2: convert parts to ints with validation
            obj_list = [int(p) for p in parts if p.isdigit()]
            if len(obj_list) != len(parts):
                raise ValueError()
        except Exception:
            LOGGER.error(
                f"Invalid objects value, should be comma separated ID list: {objects!r}"
            )
            return

        command["print"]["obj_list"] = obj_list
        self.client.publish(command)

    def _service_call_send_gcode(self, data: dict):
        command = copy.deepcopy(SEND_GCODE_TEMPLATE)
        command["print"]["param"] = f"{data.get('command')}\n"
        self.client.publish(command)

    def _service_call_send_json(self, data: dict):
        """Send a raw JSON payload to the printer, reporting whether it was sent.

        Success is only whether the payload was handed to the MQTT client; the printer
        gives no acknowledgement on the request topic.
        """
        payload = data.get("payload")
        if not isinstance(payload, str) or not payload:
            LOGGER.error("send_json: missing payload")
            return {"result": False}
        try:
            json.loads(payload)
        except ValueError:
            LOGGER.error("send_json: payload is not JSON")
            return {"result": False}
        return {"result": self.client.publish_to_printer(payload)}

    def _service_call_move_axis(self, data: dict):
        axis = data.get("axis").upper()
        distance = int(data.get("distance") or 10)

        if axis not in ["X", "Y", "Z", "HOME"] or abs(distance) > 100:
            LOGGER.error(f"Invalid axis '{axis}' or distance out of range '{distance}'")
            return False

        command = copy.deepcopy(SEND_GCODE_TEMPLATE)
        gcode = HOME_GCODE if axis == "HOME" else MOVE_AXIS_GCODE
        speed = 900 if axis == "Z" else 3000
        if axis != "HOME":
            if axis in ["Y", "Z"] and not self.get_model().is_core_xy:
                LOGGER.debug(f"Non-core XY, reversing '{axis}' axis distance")
                distance = -1 * distance
            gcode = gcode.format(axis=axis, distance=distance, speed=speed)

        command["print"]["param"] = gcode
        self.client.publish(command)

    def _service_call_extrude_retract(self, data: dict) -> dict:
        move = data.get("type").upper()
        force = data.get("force")

        if move not in ["EXTRUDE", "RETRACT"]:
            LOGGER.error(f"Invalid extrusion move '{move}'")
            return {"Success": False, "Error": "Invalid type specified: '{move}'."}

        nozzle_temp = self.get_model().temperature.active_nozzle_temperature
        if force is not True and nozzle_temp < 170:
            LOGGER.error(
                f"Nozzle temperature too low to perform extrusion: {nozzle_temp}ºC"
            )
            return {
                "Success": False,
                "Error": f"Nozzle temperature too low to perform extrusion: {nozzle_temp}ºC",
            }

        command = copy.deepcopy(SEND_GCODE_TEMPLATE)
        gcode = EXTRUDER_GCODE
        distance = (1 if move == "EXTRUDE" else -1) * 10

        gcode = gcode.format(distance=distance)

        command["print"]["param"] = gcode
        self.client.publish(command)

        return {"Success": True}

    def _get_ams_index_from_device(self, ams_device):
        ams_serial = next(iter(ams_device.identifiers))[1]
        ams_index = None
        for key in self.get_model().ams.data.keys():
            ams = self.get_model().ams.data[key]
            if ams is not None:
                if ams.serial == ams_serial:
                    # We found the right AMS.
                    ams_index = key
                    break
        return ams_index

    def _get_ams_and_tray_index_from_entity_entry(self, ams_device, entity_entry):
        # Zero-index the tray number and find the AMS index
        tray = ams_tray_number_from_unique_id(entity_entry.unique_id) - 1
        # identifiers is a set of tuples. We only have one tuple in the set - DOMAIN + serial.
        ams_index = self._get_ams_index_from_device(ams_device)
        LOGGER.debug(f"Tray {tray + 1} on AMS {ams_index}")

        return ams_index, tray

    def _get_ams_device_id(self, data: dict):
        device_id = data.get("device_id")
        if device_id is None:
            LOGGER.error(f"Invalid data payload, missing device_id: {data}")
            return None

        dev_reg = device_registry.async_get(self._hass)
        ams_device = dev_reg.async_get(device_id)
        model = ams_device.model
        if model not in AMS_MODELS_AND_EXTERNAL_SPOOL:
            LOGGER.error("Passed device is not an AMS or external spool.")
            return None

        return device_id

    def _get_ams_device_and_tray(self, data: dict):
        entity_id = data.get("entity_id")
        if entity_id is None:
            LOGGER.error(f"Invalid data payload, missing entity_id: {data}")
            return None

        # Get the AMS device
        ams_device = self._get_device_from_entity(entity_id)
        if ams_device is None:
            LOGGER.error("Unable to find AMS or external spool from entity")
            return None

        # Get the device the AMS is connected to.
        ams_parent_device_id = ams_device.via_device_id

        # Get my device id
        hadevice = self.get_ha_printer_device()

        if ams_parent_device_id != hadevice.id:
            return None

        return ams_device, entity_id

    def _service_call_filament_drying(self, data: dict):
        from homeassistant.exceptions import ServiceValidationError

        device_id = data.get("device_id")
        if device_id is None:
            LOGGER.error(f"Invalid data payload, missing device_id: {data}")
            return False

        dev_reg = device_registry.async_get(self._hass)
        ams_device = dev_reg.async_get(device_id)
        model = ams_device.model if ams_device is not None else None
        if model not in AMS_MODELS:
            LOGGER.error("Passed device is not an AMS.")
            raise ServiceValidationError(
                "Select the AMS device to dry, not the printer."
            )

        if not self.get_model().supports_feature(Features.AMS_REMOTE_DRYING):
            # The printer acknowledges the command with "success" but ignores it.
            LOGGER.error(
                "Printer firmware does not support starting or stopping AMS drying remotely."
            )
            raise ServiceValidationError(
                "This printer's firmware does not support starting or stopping AMS drying remotely "
                "(Bambu Studio and Bambu Handy don't offer it either). Use the printer screen."
            )

        ams_index = self._get_ams_index_from_device(ams_device)
        if ams_index is None:
            LOGGER.error("Unable to locate AMS.")
            raise ServiceValidationError(
                "This AMS is not currently reported by the printer."
            )
        ams = self.get_model().ams.data.get(ams_index)
        if ams is None or not ams.can_dry:
            LOGGER.error(f"The {model} can't dry filament.")
            raise ServiceValidationError(
                f"This {model} can't dry filament. Select an AMS that can."
            )
        command = copy.deepcopy(AMS_FILAMENT_DRYING_TEMPLATE)
        command["print"]["ams_id"] = ams_index

        start_command = data["service"] == "start_filament_drying"
        if start_command:
            temp = data.get("temp")
            if temp is None or temp < 45 or temp > 85:
                LOGGER.error(f"Temperature value of '{temp}' not set or out of range.")
                return False
            if temp > ams.max_drying_temperature:
                LOGGER.error(f"Temperature value of {temp}C too high for {model}.")
                return False
            command["print"]["temp"] = temp
            command["print"]["cooling_temp"] = (
                45  # Must be at least 45 or the command is ignored
            )

            duration = data.get("duration")
            if duration is None or duration < 1 or duration > 24:
                LOGGER.error(f"Duration value of '{duration}' not set or out of range.")
                return False
            command["print"]["duration"] = duration
            command["print"]["mode"] = 1
            command["print"]["rotate_tray"] = data.get("rotate_tray", False)
        else:
            command["print"]["mode"] = 0

        self.client.publish(command)

        return True

    def _service_call_read_rfid(self, data: dict):
        ams_device, entity_id = self._get_ams_device_and_tray(data)
        if entity_id is None:
            return False

        # Get the entity details.
        er = entity_registry.async_get(self._hass)
        entity_entry = er.async_get(entity_id)

        ams_index, tray_index = self._get_ams_and_tray_index_from_entity_entry(
            ams_device, entity_entry
        )
        if ams_index is None:
            LOGGER.error("Unable to locate AMS.")
            return

        if self.get_model().supports_feature(Features.AMS_READ_RFID_COMMAND):
            command = copy.deepcopy(AMS_READ_RFID_TEMPLATE)
            command["print"]["ams_id"] = ams_index
            command["print"]["slot_id"] = tray_index
        else:
            command = copy.deepcopy(SEND_GCODE_TEMPLATE)
            gcode = AMS_READ_RFID_GCODE
            gcode = gcode.format(global_tray_index=(ams_index * 4) + tray_index)
            command["print"]["param"] = gcode
        self.client.publish(command)

    def _external_spool_filament_setting_ids(self, ams_device) -> tuple[int, int]:
        """ams_id and tray_id for ams_filament_setting on an external spool.

        tray_id is hardcoded to 254 for both virtual spools. ams_id carries the
        address: 255 main, 254 deputy. Same devices as extrusion_cali_sel, which
        uses the real tray id (255 or 254) instead of this hardcoded 254.
        """
        tray_id = 254
        if self.get_model().supports_feature(Features.DUAL_NOZZLES):
            # ExternalSpool2 is index 0 / vir_slot 255 (main). The unsuffixed
            # device is index 1 / vir_slot 254 (deputy).
            suffix_ams = [("2", 255), ("", 254)]
        else:
            suffix_ams = [("", 255)]
        for suffix, ams_id in suffix_ams:
            if self._virtual_tray_identifiers(suffix) == ams_device.identifiers:
                return ams_id, tray_id
        return 255, tray_id

    def _service_call_set_filament(self, data: dict):
        ams_device, entity_id = self._get_ams_device_and_tray(data)
        if entity_id is None:
            return False

        # Get the entity details.
        er = entity_registry.async_get(self._hass)
        entity_entry = er.async_get(entity_id)
        entity_unique_id = entity_entry.unique_id

        # entity_entry.unique_id is of the form:
        #   X1C_<PRINTERSERIAL>_AMS_<AMSSERIAL>_tray_1
        # or
        #   X1C_<PRINTERSERIAL>_ExternalSpool_external_spool    # main, ams_id 255
        #   H2C_<PRINTERSERIAL>_ExternalSpool2_external_spool   # main, ams_id 255
        #   H2C_<PRINTERSERIAL>_ExternalSpool_external_spool    # deputy, ams_id 254

        external_spool = entity_unique_id.endswith("_external_spool")
        if external_spool:
            ams_index, tray_index = self._external_spool_filament_setting_ids(
                ams_device
            )
        elif not self.get_model().supports_feature(Features.AMS):
            LOGGER.error("AMS not available")
            return False
        elif ams_tray_number_from_unique_id(entity_unique_id) is not None:
            ams_index, tray_index = self._get_ams_and_tray_index_from_entity_entry(
                ams_device, entity_entry
            )
            if ams_index is None:
                LOGGER.error("Unable to locate AMS.")
                return
            ams_trays = self.get_model().ams.data[ams_index].tray
            if tray_index >= len(ams_trays):
                LOGGER.error(f"AMS {ams_index + 1} has no tray {tray_index + 1}")
                return
            ams_tray = ams_trays[tray_index]
            # A spool without an RFID tag carries no filament metadata until
            # set_filament writes it, so on firmware that omits the per-tray
            # `state` field `empty` stays True for it. Trust the AMS presence bit
            # in that case, or set_filament could never configure such a spool.
            if ams_tray.empty and ams_tray.exists is not True:
                LOGGER.error(f"AMS {ams_index + 1} tray {tray_index + 1} is empty")
                return
        else:
            LOGGER.error("An AMS tray or external spool is required")
            return False

        tray_color = data.get("tray_color", "")
        # Allow them to include the preceding # in the provided color string.
        tray_color = tray_color.replace("#", "")
        if len(tray_color) == 6:
            # If the provided string is RRGGBB, we need to add the AA value to make it an opaque RRGGBBAA
            tray_color = f"{tray_color}FF"
        # String must be upper case
        tray_color = tray_color.upper()

        command = copy.deepcopy(AMS_FILAMENT_SETTING_TEMPLATE)
        command["print"]["ams_id"] = ams_index
        command["print"]["tray_info_idx"] = data.get("tray_info_idx", "")
        command["print"]["tray_id"] = tray_index
        if external_spool:
            # Bambu Studio sends slot_id 0 here too, an X2D hangs without it
            command["print"]["slot_id"] = 0
        command["print"]["tray_color"] = tray_color
        command["print"]["tray_type"] = data.get("tray_type", "")
        command["print"]["nozzle_temp_min"] = data.get("nozzle_temp_min", "200")
        command["print"]["nozzle_temp_max"] = data.get("nozzle_temp_max", "240")

        self.client.publish(command)
        self.get_model().ams.select_default_k_value(
            ams_index, tray_index, command["print"]["tray_info_idx"]
        )

    def _service_call_get_filament_data(self, data: dict):
        # Create a copy of FILAMENT_DATA
        combined_data = FILAMENT_DATA.copy()

        # Only add entries from slicer_settings that don't exist in FILAMENT_DATA otherwise named custom settings entries
        # overwrite the default settings. We can only support one entry per filament id.
        for filament_id, filament_data in self.client.slicer_settings.filaments.items():
            if filament_id not in FILAMENT_DATA:
                combined_data[filament_id] = filament_data

        return combined_data

    def _service_call_force_filament_sync(self, data: dict):
        username = self.config_entry.options.get("username", "")
        coordinator = next(
            (
                inventory
                for inventory in self._hass.data.get(
                    FILAMENT_INVENTORY_DATA, {}
                ).values()
                if inventory.username == username
            ),
            None,
        )
        if coordinator is None:
            LOGGER.warning(
                "force_filament_sync called but no Filament Inventory entry exists for this account."
            )
            return False
        self._hass.async_create_task(coordinator.async_request_refresh())
        return True

    def _service_call_retry_load_filament(self, data: dict):
        return self.client.publish(RETRY_LOAD_FILAMENT_TEMPLATE)

    def _service_call_done_load_filament(self, data: dict):
        return self.client.publish(DONE_LOAD_FILAMENT_TEMPLATE)

    def _service_call_load_filament(self, data: dict):
        ams_device, entity_id = self._get_ams_device_and_tray(data)
        if entity_id is None:
            return False

        # Printers with older firmware require a different method to change
        # filament. For now, only support newer firmware.
        if not self.get_model().supports_feature(Features.AMS_SWITCH_COMMAND):
            LOGGER.error(
                "Loading filament is not available for this printer's firmware version, please update it"
            )
            return False

        # Get the entity details.
        er = entity_registry.async_get(self._hass)
        entity_entry = er.async_get(entity_id)
        entity_unique_id = entity_entry.unique_id
        # entity_entry.unique_id is of the form:
        #   X1C_<PRINTERSERIAL>_AMS_<AMSSERIAL>_tray_1
        # or
        #   X1C_<PRINTERSERIAL>_ExternalSpool_external_spool
        #   H2C_<PRINTERSERIAL>_ExternalSpool_external_spool  # Left
        #   H2C_<PRINTERSERIAL>_ExternalSpool2_external_spool # Right

        temperature = int(data.get("temperature", 0))

        if entity_unique_id.endswith("_external_spool"):
            ams_index = 255
            tray = 0
            target = 254
            # search selected external spool by identifier
            suffices = [""]
            if len(self.get_model().external_spool) == 2:
                suffices = ["2", ""]
            for i, ext_spool in enumerate(self.get_model().external_spool):
                if (
                    self._virtual_tray_identifiers(suffices[i])
                    == ams_device.identifiers
                ):
                    ams_index = 255 - i
                    # Unless a target temperature override is set, try and find the
                    # midway temperature of the filament set in the ext spool
                    if data.get("temperature") is None and not ext_spool.empty:
                        temperature = (
                            int(ext_spool.nozzle_temp_min)
                            + int(ext_spool.nozzle_temp_max)
                        ) // 2
                    break
        elif not self.get_model().supports_feature(Features.AMS):
            LOGGER.error("AMS not available")
            return False
        elif re.search(r"tray_([1-4])$", entity_unique_id):
            ams_index, tray = self._get_ams_and_tray_index_from_entity_entry(
                ams_device, entity_entry
            )
            if ams_index is None:
                LOGGER.error("Unable to locate AMS.")
                return
            # old protocol
            target = ams_index * 4 + tray

            ams_tray = self.get_model().ams.data[ams_index].tray[tray]
            if ams_tray.empty:
                LOGGER.error(f"AMS {ams_index + 1} tray {tray + 1} is empty")
                return

            # Unless a target temperature override is set, try and find the
            # midway temperature of the filament set in the ext spool
            if data.get("temperature") is None:
                temperature = (
                    int(ams_tray.nozzle_temp_min) + int(ams_tray.nozzle_temp_max)
                ) // 2
        else:
            LOGGER.error("An AMS tray or external spool is required")
            return False

        command = copy.deepcopy(SWITCH_AMS_TEMPLATE)
        command["print"]["ams_id"] = ams_index
        command["print"]["slot_id"] = tray
        command["print"]["target"] = target
        command["print"]["tar_temp"] = temperature
        self.client.publish(command)

    def _service_call_unload_filament(self, data: dict):
        device_id = self._get_ams_device_id(data)
        if device_id is None:
            return False

        dev_reg = device_registry.async_get(self._hass)
        ams_device = dev_reg.async_get(device_id)
        ams_index = self._get_ams_index_from_device(ams_device)
        if ams_index is None:
            # External Spool
            ams_index = 255

        # Printers with older firmware require a different method to change
        # filament. For now, only support newer firmware.
        if not self.get_model().supports_feature(Features.AMS_SWITCH_COMMAND):
            LOGGER.error(
                "Loading filament is not available for this printer's firmware version, please update it"
            )
            return False

        command = copy.deepcopy(SWITCH_AMS_TEMPLATE)
        command["print"]["ams_id"] = ams_index
        command["print"]["slot_id"] = 255
        command["print"]["target"] = 255
        self.client.publish(command)

    def _service_call_print_project_file(self, data: dict):
        command = build_print_project_file_command(
            self.config_entry.data["device_type"], data
        )
        self.client.publish(command)

    async def _async_update_data(self):
        LOGGER.debug("_async_update_data() called")
        device = self.get_model()
        return device

    def _update_data(self):
        device = self.get_model()
        try:
            self.async_set_updated_data(device)
        except Exception as e:
            LOGGER.error("An exception occurred calling async_set_updated_data():")
            LOGGER.error(f"Exception type: {type(e)}")
            LOGGER.error(f"Exception data: {e}")

    def _update_printer_name(self):
        name = self.get_model().info.name
        if name == self.config_entry.options.get("name"):
            return
        LOGGER.debug(f"Printer was renamed to '{name}'")
        self._hass.config_entries.async_update_entry(
            self.config_entry, options={**self.config_entry.options, "name": name}
        )
        self._update_data()

    def _update_printer_error(self):
        device = self.get_model()
        errors = [
            {
                "code": device.hms.errors[f"{number}-Code"],
                "error": device.hms.errors[f"{number}-Error"],
                "url": device.hms.errors[f"{number}-Wiki"],
            }
            for number in range(1, device.hms.error_count + 1)
        ]
        current_codes = {error["code"] for error in errors}

        if device.hms.error_count == 0:
            had_errors = bool(self._hms_error_codes)
            self._hms_error_codes.clear()
            self._pending_hms_errors.clear()
            if not had_errors:
                return
            hadevice = self.get_ha_printer_device()
            if hadevice is None:
                LOGGER.debug(
                    "_update_printer_error: device not registered yet, skipping"
                )
                return
            event_data = {
                "device_id": hadevice.id,
                "name": self.config_entry.options.get("name", ""),
                "type": "event_printer_error_cleared",
            }
            LOGGER.debug(f"EVENT: HMS errors cleared: {event_data}")
            self._hass.bus.async_fire(f"{DOMAIN}_event", event_data)
            return

        new_errors = [
            error for error in errors if error["code"] not in self._hms_error_codes
        ]
        self._hms_error_codes = current_codes
        self._pending_hms_errors = [
            error
            for error in self._pending_hms_errors
            if error["code"] in current_codes
        ]
        pending_codes = {error["code"] for error in self._pending_hms_errors}
        self._pending_hms_errors.extend(
            error for error in new_errors if error["code"] not in pending_codes
        )

        hadevice = self.get_ha_printer_device()
        if hadevice is None:
            LOGGER.debug(
                "_update_printer_error: device not registered yet, queuing new errors"
            )
            return

        for error in self._pending_hms_errors:
            event_data = {
                "device_id": hadevice.id,
                "name": self.config_entry.options.get("name", ""),
                "type": "event_printer_error",
                **error,
            }
            LOGGER.debug(f"EVENT: HMS errors: {event_data}")
            self._hass.bus.async_fire(f"{DOMAIN}_event", event_data)
        self._pending_hms_errors.clear()

    def _update_print_error(self):
        hadevice = self.get_ha_printer_device()
        if hadevice is None:
            LOGGER.debug("_update_print_error: device not registered yet, skipping")
            return

        device = self.get_model()
        if device.print_error.on == 0:
            event_data = {
                "device_id": hadevice.id,
                "name": self.config_entry.options.get("name", ""),
                "type": "event_print_error_cleared",
            }
            LOGGER.debug(f"EVENT: print_error cleared: {event_data}")
        else:
            event_data = {
                "device_id": hadevice.id,
                "name": self.config_entry.options.get("name", ""),
                "type": "event_print_error",
            }
            event_data["code"] = device.print_error.error["code"]
            event_data["error"] = device.print_error.error["error"]
            LOGGER.debug(f"EVENT: print_error: {event_data}")
        self._hass.bus.async_fire(f"{DOMAIN}_event", event_data)

    def _update_device_info(self):
        if not self._updatedDevice:
            device = self.get_model()
            new_sw_ver = device.info.sw_ver
            new_hw_ver = device.info.hw_ver
            LOGGER.debug(f"'{new_sw_ver}' '{new_hw_ver}'")
            if new_sw_ver != "unknown":
                dev_reg = device_registry.async_get(self._hass)
                hadevice = self.get_ha_printer_device()
                dev_reg.async_update_device(
                    hadevice.id,
                    sw_version=new_sw_ver,
                    hw_version=new_hw_ver,
                    serial_number=self.config_entry.data["serial"],
                )
                self._updatedDevice = True

    def _request_reinitialize(self):
        """Reinitialize the sensors, after the pass already in progress if there is one.

        A reconnecting printer can fire event_printer_ready several times in quick succession.
        Adding and removing an RTSP camera awaits go2rtc, so overlapping passes can remove it
        while another pass is still adding it. That leaves behind a camera state without a
        registry entry, and the next pass then registers the camera under a new numbered
        entity ID (#2337). Requests made during a pass share a single follow-up pass, which is
        needed as the pass in progress may have already read the model."""
        self._reinitialize_requested = True
        self.hass.async_create_task(self._run_requested_reinitializes())

    async def _run_requested_reinitializes(self):
        async with self._reinitialize_lock:
            if not self._reinitialize_requested or self._shutdown:
                # An earlier pass already covered this request.
                return
            self._reinitialize_requested = False
            await self._reinitialize_sensors()

    async def async_stop_reinitialize(self):
        """Stop reinitializing sensors and wait for a pass in progress to stop.

        Call before unloading the platforms, as a pass must not overlap that either."""
        self._shutdown = True
        try:
            async with asyncio.timeout(REINITIALIZE_STOP_TIMEOUT):
                async with self._reinitialize_lock:
                    pass
        except TimeoutError:
            # Don't block the unload forever: the pass may itself be waiting for the config
            # entry setup lock, which Home Assistant holds during an unload.
            LOGGER.warning("Timed out waiting for sensor reinitialization to stop")

    async def _reinitialize_sensors(self):
        LOGGER.debug("_reinitialize_sensors START")
        LOGGER.debug("async_forward_entry_unload")
        for platform in PLATFORMS:
            await self.hass.config_entries.async_forward_entry_unload(
                self.config_entry, platform
            )
        if self._shutdown:
            LOGGER.debug("_reinitialize_sensors stopped: integration is unloading")
            return
        LOGGER.debug("async_forward_entry_setups")
        await self.hass.config_entries.async_forward_entry_setups(
            self.config_entry, PLATFORMS
        )
        if self._shutdown:
            LOGGER.debug("_reinitialize_sensors stopped: integration is unloading")
            return
        LOGGER.debug("_reinitialize_sensors DONE")

        # Versions may have changed so update those now that the device and sensors are ready.
        self._update_device_info()

        # Allow HA entity platform to finish adding entities before we try to delete dead ones.
        # Needs to delay two event loop ticks as entity addition is doubly async.
        await asyncio.sleep(0)
        await asyncio.sleep(0)

        # Check for dead entities and clean them up
        LOGGER.debug("Checking for dead entities to remove")
        self._remove_dead_entities()
        self._update_printer_error()

    def _remove_dead_entities(self):
        """Remove entities no longer created by the integration."""

        entity_registry = er.async_get(self.hass)
        dev_reg = device_registry.async_get(self.hass)
        config_entry_id = self.config_entry.entry_id

        entities = [
            entry
            for entry in entity_registry.entities.values()
            if entry.config_entry_id == config_entry_id
        ]

        for entity in entities:
            state = self.hass.states.get(entity.entity_id)
            if state is not None and state.attributes.get("restored") is True:
                device = (
                    dev_reg.async_get(entity.device_id) if entity.device_id else None
                )
                if device is not None and device.model == "E1 Air Purifier":
                    # The accessory may simply be unplugged or still awaiting version
                    # metadata. Preserve its entities and user configuration.
                    continue
                LOGGER.debug(f"{entity.entity_id} is DEAD. Removing it.")
                entity_registry.async_remove(entity.entity_id)

    def _printer_ready(self):
        LOGGER.debug(f"_printer_ready: {self.config_entry.data['serial']}")

        # First clean up orphaned AMS devices such as when an AMS is moved between printers.
        existing_ams_devices = []
        for index in self.get_model().ams.data.keys():
            ams_entry = self.get_model().ams.data[index]
            if ams_entry is not None:
                existing_ams_devices.append(ams_entry.serial)

        config_entry_id = self.config_entry.entry_id
        dev_reg = device_registry.async_get(self._hass)
        # Without a complete picture of the attached AMS units, a registered one that is missing
        # from our data may simply not have been identified yet. A later version payload that
        # fills in the serial fires event_printer_ready, which brings us back here.
        ams_identities_resolved = self.get_model().ams_identities_resolved
        ams_devices_to_remove = []
        for device in device_registry.async_entries_for_config_entry(
            dev_reg, config_entry_id
        ):
            # This device is associated with this printer.
            is_known_ams = device.model in ("AMS", "AMS Lite", "AMS 2 Pro", "AMS HT")
            is_placeholder_ams = device.model in ("Unknown", *AMS_MODELS) and any(
                (DOMAIN, serial) in device.identifiers
                for serial in AMS_PLACEHOLDER_SERIALS
            )
            if is_known_ams or is_placeholder_ams:
                # push_status can create an AMS placeholder before version metadata is
                # available. Older versions registered that placeholder with an identifier
                # that isn't a serial; always discard it so the real serial can own the device.
                # Every printer used the same identifier, so the device is shown under all of
                # them, named after whichever registered it last. HA 2026.8 split it into one
                # device per printer, all with that name, so the name doesn't say whose it is.
                ams_serial = list(device.identifiers)[0][1]
                if is_placeholder_ams or (
                    ams_identities_resolved and ams_serial not in existing_ams_devices
                ):
                    LOGGER.debug(f"Found stale attached AMS with serial {ams_serial}")
                    ams_devices_to_remove.append(device.id)

        for device in ams_devices_to_remove:
            LOGGER.debug("Removing stale AMS.")
            dev_reg.async_remove_device(device)

        # Clean up orphaned Hotend Rack device if printer no longer has one.
        if not self.get_model().supports_feature(Features.HOTEND_RACK):
            for device in device_registry.async_entries_for_config_entry(
                dev_reg, config_entry_id
            ):
                if device.model == "Hotend Rack":
                    LOGGER.debug("Removing stale Hotend Rack device.")
                    dev_reg.async_remove_device(device.id)

        # And now we can reinitialize the sensors, which will trigger device creation as necessary.
        self._request_reinitialize()

    def get_local_media_url(self, file_path: str | None) -> str | None:
        """Return the /local/ URL for a file under the HA www folder, or None if it isn't served."""
        if file_path is None:
            return None
        try:
            relative = Path(file_path).relative_to(Path(self._hass.config.path("www")))
        except ValueError:
            return None
        return f"/local/{relative.as_posix()}"

    def _publish_timelapse_downloaded(self):
        hadevice = self.get_ha_printer_device()
        if hadevice is None:
            LOGGER.debug(
                "_publish_timelapse_downloaded: device not registered yet, skipping"
            )
            return
        path = self.get_model().print_job.last_timelapse_path
        event_data = {
            "device_id": hadevice.id,
            "name": self.config_entry.options.get("name", ""),
            "type": "event_timelapse_downloaded",
            "path": path,
            "url": self.get_local_media_url(path),
        }
        LOGGER.debug(f"BUS EVENT: event_timelapse_downloaded: {event_data}")
        self._hass.bus.async_fire(f"{DOMAIN}_event", event_data)

    def _publish_active_tray_changed(self):
        model = self.get_model()
        if model.last_active_tray_change is None:
            return
        (previous_ams_index, previous_tray_index), (ams_index, tray_index) = (
            model.last_active_tray_change
        )
        active_tray = model.ams.active_tray
        self.PublishDeviceTriggerEvent(
            "event_active_tray_changed",
            ams_index=ams_index,
            tray_index=tray_index,
            previous_ams_index=previous_ams_index,
            previous_tray_index=previous_tray_index,
            filament=None if active_tray is None else active_tray.name,
        )

    def PublishDeviceTriggerEvent(self, event: str, **extra_data):
        hadevice = self.get_ha_printer_device()
        if hadevice is None:
            # Events can arrive during initial connect, before the device entry exists.
            LOGGER.debug(
                f"PublishDeviceTriggerEvent: device not registered yet, skipping {event}"
            )
            return

        event_data = {
            "device_id": hadevice.id,
            "name": self.config_entry.options.get("name", ""),
            "type": event,
            **extra_data,
        }
        if event != "event_print_layer_changed":
            LOGGER.debug(f"BUS EVENT: {event}: {event_data}")
        self._hass.bus.async_fire(f"{DOMAIN}_event", event_data)

    def image_update_signal(self, image_type: str) -> str:
        """Dispatcher signal for targeted image entity updates."""
        return f"{DOMAIN}_{self.config_entry.data['serial']}_{image_type}_image_update"

    def get_model(self):
        return self.client.get_device()

    def get_ha_printer_device(self):
        """Find the printer's device registry entry.

        async_get_device lookups by identifier are deprecated as of HA 2026.9
        because identifiers are no longer unique across config entries, so scan
        just this config entry's devices instead."""
        dev_reg = device_registry.async_get(self._hass)
        printer_identifier = (DOMAIN, self.get_model().info.serial)
        for device in device_registry.async_entries_for_config_entry(
            dev_reg, self.config_entry.entry_id
        ):
            if printer_identifier in device.identifiers:
                return device
        return None

    def _via_device(self) -> dict:
        """DeviceInfo arguments that link a device to its parent printer.

        HA 2026.8 deprecated the via_device identifier tuple in favor of
        via_device_id; older versions don't accept via_device_id at all.
        Pass these to the DeviceInfo constructor: HA 2026.12 made DeviceInfo
        a dataclass and deprecated setting its fields by key."""
        if "via_device_id" in DeviceInfo.__annotations__:
            printer_device = self.get_ha_printer_device()
            if printer_device is None:
                return {}
            return {"via_device_id": printer_device.id}
        return {"via_device": (DOMAIN, self.config_entry.data["serial"])}

    def get_printer_device(self):
        printer_serial = self.config_entry.data["serial"]
        device_type = self.config_entry.data["device_type"]

        return DeviceInfo(
            identifiers={(DOMAIN, printer_serial)},
            name=f"{device_type}_{printer_serial}",
            manufacturer=BRAND,
            model=device_type,
            hw_version=self.get_model().info.hw_ver,
            sw_version=self.get_model().info.sw_ver,
        )

    def get_ams_device(self, index):
        printer_serial = self.config_entry.data["serial"]
        device_type = self.config_entry.data["device_type"]
        ams = self.get_model().ams.data[index]
        device_name = f"{device_type}_{printer_serial}_{ams.device_name_suffix}"
        ams_serial = self.get_model().ams.data[index].serial
        model = self.get_model().ams.data[index].model

        device_info = DeviceInfo(
            identifiers={(DOMAIN, ams_serial)},
            name=device_name,
            model=model,
            manufacturer=BRAND,
            hw_version=self.get_model().ams.data[index].hw_version,
            sw_version=self.get_model().ams.data[index].sw_version,
            **self._via_device(),
        )
        return device_info

    def _virtual_tray_identifiers(self, suffix: str) -> set:
        return {(DOMAIN, f"{self.config_entry.data['serial']}_ExternalSpool{suffix}")}

    def get_virtual_tray_device(self, suffix: str):
        printer_serial = self.config_entry.data["serial"]
        device_type = self.config_entry.data["device_type"]
        device_name = f"{device_type}_{printer_serial}_ExternalSpool{suffix}"

        device_info = DeviceInfo(
            identifiers=self._virtual_tray_identifiers(suffix),
            name=device_name,
            model="External Spool",
            manufacturer=BRAND,
            hw_version="",
            sw_version="",
            **self._via_device(),
        )
        return device_info

    def get_panda_device(self, kind: str):
        """DeviceInfo for a BIQU Panda device linked to this printer (see panda_devices.py)."""
        from .panda_devices import PANDA_KINDS, device_identifier, firmware_version

        printer_serial = self.config_entry.data["serial"]
        device_type = self.config_entry.data["device_type"]
        spec = PANDA_KINDS[kind]
        client = self.panda_devices.get(kind)

        device_info = DeviceInfo(
            identifiers={device_identifier(self, kind)},
            name=f"{device_type}_{printer_serial}_{spec.identifier_suffix}",
            model=spec.model,
            manufacturer="BIQU",
            sw_version=(firmware_version(kind, client) if client else None) or "",
            configuration_url=f"http://{client.host}/" if client else None,
            **self._via_device(),
        )
        return device_info

    def get_hotend_rack_device(self):
        printer_serial = self.config_entry.data["serial"]
        device_type = self.config_entry.data["device_type"]
        device_name = f"{device_type}_{printer_serial}_HotendRack"

        device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{printer_serial}_HotendRack")},
            name=device_name,
            model="Hotend Rack",
            manufacturer=BRAND,
            hw_version="",
            sw_version="",
            **self._via_device(),
        )
        return device_info

    def get_air_purifier_device(self):
        purifier = self.get_model().air_purifier
        printer_serial = self.config_entry.data["serial"]
        device_type = self.config_entry.data["device_type"]
        device_info = DeviceInfo(
            identifiers={(DOMAIN, purifier.serial)},
            name=f"{device_type}_{printer_serial}_AirPurifier",
            model=purifier.model or "E1 Air Purifier",
            manufacturer=BRAND,
            hw_version=purifier.hw_version,
            sw_version=purifier.sw_version,
            **self._via_device(),
        )
        return device_info

    def get_option_enabled(self, option: Options):
        options = dict(self.config_entry.options)

        default = False
        match option:
            case Options.CAMERA:
                default = True

        return options.get(OPTION_NAME[option], default)

    async def set_option_enabled(self, option: Options, enable: bool):
        LOGGER.debug(f"Setting {OPTION_NAME[option]} to {enable}")
        options = dict(self.config_entry.options)

        # First make sure we have at least a default value present to compare against.
        if OPTION_NAME[option] not in options:
            options[OPTION_NAME[option]] = self.get_option_enabled(option)

        # Only apply the change if it differs from the current setting.
        if options[OPTION_NAME[option]] != enable:
            options[OPTION_NAME[option]] = enable
            self._hass.config_entries.async_update_entry(
                entry=self.config_entry,
                title=self.get_model().info.serial,
                data=self.config_entry.data,
                options=options,
            )

            # Refresh all entities to handle deleted/added entities.
            self._printer_ready()

            if option == Options.CAMERA:
                # Camera option changed, need to poke bambu client to update its camera state:
                self.client.set_camera_enabled(enable)

    def get_print_snapshot_interval(self) -> int:
        """Seconds between print snapshots, 0 when they are turned off."""
        from .const import OPTION_PRINT_SNAPSHOT_INTERVAL

        value = self.config_entry.options.get(OPTION_PRINT_SNAPSHOT_INTERVAL) or 0
        try:
            return max(0, int(value))
        except ValueError:
            return 0

    def set_print_snapshot_interval(self, seconds: int) -> None:
        """Store the print snapshot interval without reloading the integration."""
        from .const import OPTION_PRINT_SNAPSHOT_INTERVAL

        if seconds == self.get_print_snapshot_interval():
            return
        options = dict(self.config_entry.options)
        options[OPTION_PRINT_SNAPSHOT_INTERVAL] = seconds
        self._hass.config_entries.async_update_entry(self.config_entry, options=options)
        # Let the snapshot image entity pick up the new interval straight away.
        self.async_update_listeners()

    def get_option_value(self, option: Options) -> int:
        options = dict(self.config_entry.options)
        default = 0
        return options.get(OPTION_NAME[option], default)

    async def set_option_value(self, option: Options, value: int):
        LOGGER.debug(f"Setting {OPTION_NAME[option]} to {value}")
        options = dict(self.config_entry.options)

        # First make sure we have at least a default value present to compare against.
        if OPTION_NAME[option] not in options:
            options[OPTION_NAME[option]] = self.get_option_enabled(option)

        if options[OPTION_NAME[option]] != value:
            options[OPTION_NAME[option]] = value
            self._hass.config_entries.async_update_entry(
                entry=self.config_entry,
                title=self.get_model().info.serial,
                data=self.config_entry.data,
                options=options,
            )

            # Force reload of integration to effect cache update.
            return await self.hass.config_entries.async_reload(self._entry.entry_id)

    def _report_generic_issue(self, issue: str, force: bool = False):

        issue_id = f"{issue}_{self.get_model().info.serial}"

        # Check if the issue already exists
        registry = issue_registry.async_get(self._hass)
        existing_issue = registry.async_get_issue(domain=DOMAIN, issue_id=issue_id)

        if force:
            # Delete issue so we can re-create it but only ever have one in the list.
            if existing_issue is not None:
                issue_registry.async_delete_issue(
                    hass=self._hass, domain=DOMAIN, issue_id=issue_id
                )
        else:
            # Home Assistant keeps non-persistent issues across a restart but loads them back
            # inactive (hidden) until they are created again, so only an active issue counts.
            # Creating an inactive one again keeps it ignored if the user ignored it.
            if existing_issue is not None and existing_issue.active:
                # Issue already exists, no need to create it again
                return

        # Report the issue
        LOGGER.debug(f"Creating issue for {issue}")
        if force:
            severity = issue_registry.IssueSeverity.ERROR
        else:
            severity = issue_registry.IssueSeverity.WARNING
        issue_registry.async_create_issue(
            hass=self._hass,
            domain=DOMAIN,
            issue_id=issue_id,
            is_fixable=False,
            severity=severity,
            translation_key=issue,
            translation_placeholders={"device": f"'{self.printer_display_name()}'"},
        )

    def printer_display_name(self) -> str:
        """Name of the printer for repair text and the print history.

        LAN setups made before v2.2.17 saved an empty name (#2429), so fall back to
        the name shown for the printer's device, then to the name a LAN setup gives it now.
        """
        name = self.config_entry.options.get("name")
        if name:
            return name
        hadevice = self.get_ha_printer_device()
        if hadevice is not None and (hadevice.name_by_user or hadevice.name):
            return hadevice.name_by_user or hadevice.name
        data = self.config_entry.data
        return f"{data['device_type']}-{data['serial']}"

    async def _async_handle_access_denied(self):
        # The printer refused the MQTT connection with CONNACK code 5. The usual cause is a
        # rotated LAN access code - a factory reset regenerates it - and retrying can never
        # recover from that, so the client has already stopped. For cloud-linked printers
        # Bambu Cloud already knows the new code (it's how Bambu Studio and Handy reconnect
        # after a reset), so try to refresh it silently before asking the user for anything.
        #
        # Note code 5 is also seen when the printer is powered off (#1863), so the stored
        # code is only replaced when the cloud reports a genuinely different one.
        if self._access_denied_handled:
            return
        self._access_denied_handled = True

        options = self.config_entry.options
        auth_token = options.get("auth_token", "")
        serial = self.config_entry.data["serial"]
        if auth_token != "":
            bambu_cloud = BambuCloud(
                options.get("region", ""),
                options.get("email", ""),
                options.get("username", ""),
                auth_token,
            )
            from .pybambu.bambu_cloud import CloudAuthError

            try:
                devices = await self._hass.async_add_executor_job(
                    bambu_cloud.get_device_list, True
                )
            except CloudAuthError:
                devices = None
                if not options.get("local_mqtt", False):
                    # Through the cloud broker the printer logs in with this token, not
                    # the access code, so the token is what was refused (#2469).
                    LOGGER.warning(
                        "Bambu Cloud rejected the saved login. Sign in again to reconnect."
                    )
                    self._report_authentication_issue()
                    return
            device = next(
                (device for device in devices or [] if device.get("dev_id") == serial),
                None,
            )
            new_access_code = (
                "" if device is None else device.get("dev_access_code", "")
            )
            if new_access_code != "" and new_access_code != options.get(
                "access_code", ""
            ):
                LOGGER.info(
                    "Printer rejected the access code but Bambu Cloud reports a new one. Updating the config entry and reloading."
                )
                new_options = dict(options)
                new_options["access_code"] = new_access_code
                self._hass.config_entries.async_update_entry(
                    entry=self.config_entry,
                    data=self.config_entry.data,
                    options=new_options,
                )
                await self.hass.config_entries.async_reload(self.config_entry.entry_id)
                return
            if new_access_code != "" and new_access_code == options.get(
                "access_code", ""
            ):
                # The stored code still matches the cloud - the rejection has another cause,
                # such as the printer being powered off or mid-boot. Nothing to repair here,
                # unless the printer moved and another one now has its old address.
                LOGGER.debug(
                    "Printer rejected the access code but it matches Bambu Cloud. Not an access code problem."
                )
                self._start_listening_for_printer()
                return
        # LAN-only setup, or the cloud lookup failed - the user has to read the new code off
        # the printer's screen, so tell them with a visible repair issue instead of a log line.
        self._report_access_code_rejected_issue()

    def _start_listening_for_printer(self):
        # A local connection only has the stored address to go by, so it never recovers on its
        # own when the router gives the printer a different one. The printer's own LAN
        # announcements say where it went, without asking Bambu Cloud. Called for every failed
        # connection attempt, so every few seconds while the printer is off.
        from .printer_address import can_follow

        if self._listening_for_printer or not can_follow(self.config_entry.options):
            return
        self._listening_for_printer = True
        self._hass.async_create_task(self._async_open_announcement_listener())

    async def _async_open_announcement_listener(self):
        from .printer_address import listen_for_printer

        transport = await listen_for_printer(
            self.config_entry.data["serial"], self._printer_announced
        )
        if transport is None:
            return
        if (
            not self._listening_for_printer
            or self._shutdown
            or self._announcement_listener is not None
        ):
            # Connected again, or unloaded, while the socket was being opened.
            transport.close()
            return
        self._announcement_listener = transport

    def _stop_listening_for_printer(self):
        self._listening_for_printer = False
        if self._announcement_listener is not None:
            self._announcement_listener.close()
            self._announcement_listener = None

    @callback
    def _printer_announced(self, address: str):
        # Arrives every few seconds from a printer that is switched on.
        if (
            address == self.config_entry.options.get("host")
            or self._address_check_running
        ):
            return
        if self._failed_address is not None:
            failed_address, failed_at = self._failed_address
            if (
                failed_address == address
                and time.monotonic() - failed_at < ADDRESS_RETRY_INTERVAL
            ):
                return
        self._address_check_running = True
        # In the background as it can take half a minute, which would hold up startup.
        self._hass.async_create_background_task(
            self._async_follow_moved_printer(address),
            name="bambu_lab printer address check",
        )

    async def _async_follow_moved_printer(self, address: str):
        from .printer_address import verify_moved_printer

        try:
            changes = await self._hass.async_add_executor_job(
                verify_moved_printer,
                self.config_entry.data,
                self.config_entry.options,
                address,
            )
        except Exception as e:
            LOGGER.error(
                f"Checking the printer's new address failed: {type(e)} Args: {e}"
            )
            changes = None
        finally:
            self._address_check_running = False
        if changes is None:
            self._failed_address = (address, time.monotonic())
            return
        if self._shutdown:
            return
        self._stop_listening_for_printer()
        LOGGER.info(
            f"Printer moved to {changes['host']}. Updating the config entry and reloading."
        )
        self._hass.config_entries.async_update_entry(
            entry=self.config_entry,
            data=self.config_entry.data,
            options={**self.config_entry.options, **changes},
        )
        await self.hass.config_entries.async_reload(self.config_entry.entry_id)

    def _report_access_code_rejected_issue(self):
        self._report_generic_issue("access_code_rejected", True)

    def _report_authentication_issue(self):
        # issue_id's are permanent - once ignored they will never show again so we need a unique id
        # per occurrence per integration instance. That does mean we'll fire a new issue every single
        # print attempt since that's when we'll typically encounter the authentication failure as we
        # attempt to get slicer settings.
        self._report_generic_issue("authentication_failed", True)

    def _report_no_external_storage_issue(self):
        self._report_generic_issue("no_external_storage")

    def _report_live_view_disabled_issue(self):
        self._report_generic_issue("live_view_disabled")

    def _clear_live_view_disabled_issue(self):
        issue_id = f"live_view_disabled_{self.get_model().info.serial}"
        LOGGER.debug("Live view enabled on the printer, clearing repair issue")
        issue_registry.async_delete_issue(
            hass=self._hass, domain=DOMAIN, issue_id=issue_id
        )

    def _report_encryption_enabled_issue(self, force: bool = False):
        self._report_generic_issue("mqtt_encryption_enabled", force)

    def _handle_encryption_enabled(self):
        self._report_encryption_enabled_issue()
        if not self._controls_set_up:
            # The requirement was there at startup: the setup that follows skips the controls.
            return
        # The printer started requiring signed MQTT commands (developer mode turned off), so the
        # existing control entities no longer work. Set up the entities again without them.
        LOGGER.info("Printer now requires signed MQTT commands. Removing the controls.")
        self._hass.async_create_task(self._reinitialize_sensors())

    def _handle_encryption_disabled(self):
        # The printer stopped requiring signed MQTT commands (developer mode turned on).
        # Control entities are only created at setup when signing isn't required, so
        # clear the repair issue and reload to bring them back.
        LOGGER.info(
            "Printer no longer requires signed MQTT commands. Reloading to restore controls."
        )
        issue_registry.async_delete_issue(
            hass=self._hass,
            domain=DOMAIN,
            issue_id=f"mqtt_encryption_enabled_{self.get_model().info.serial}",
        )
        self._hass.async_create_task(
            self.hass.config_entries.async_reload(self.config_entry.entry_id)
        )

    def _report_hybrid_mode_blocking_issue(self, force: bool = False):
        self._report_generic_issue("hybrid_mode_blocking", force)

    def get_file_cache_directory(self, serial: str | None = None) -> str:
        """Get the file cache directory for this printer."""
        if serial is None:
            serial = self.get_model().info.serial
        # Never under www/: Home Assistant serves that at /local/ without authentication (#2167).
        path = file_cache_dir(self._hass, serial)
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError as err:
            LOGGER.error(f"Could not create file cache directory '{path}': {err}")
        return str(path)

    async def get_cached_files(self, file_type: str) -> list[dict[str, Any]]:
        """Get cached file metadata without scanning the filesystem on the event loop."""
        return await self.hass.async_add_executor_job(self._get_cached_files, file_type)

    def _get_cached_files(self, file_type: str) -> list[dict[str, Any]]:
        """Synchronously scan the selected cache folder for files and thumbnails."""
        cache_dir = self.get_file_cache_directory()
        if not cache_dir:
            return []

        cache_dir = os.path.join(cache_dir, file_type)
        if not os.path.exists(cache_dir):
            return []

        files = []
        cache_path = Path(cache_dir)
        cache_root = Path(
            self.get_file_cache_directory()
        )  # Get the root cache directory

        # Define file type patterns
        type_patterns = {
            "prints": ["*.3mf"],
            "gcode": ["*.gcode"],
            "timelapse": ["*.mp4", "*.avi", "*.mov"],
        }

        patterns = type_patterns.get(file_type, ["*"])

        for pattern in patterns:
            for file_path in cache_path.rglob(pattern):
                if file_path.is_file():
                    # Get file stats
                    stat = file_path.stat()

                    # Determine file type
                    file_ext = file_path.suffix.lower()
                    if file_ext == ".3mf":
                        detected_type = "prints"
                    elif file_ext == ".gcode":
                        detected_type = "gcode"
                    elif file_ext in [".mp4", ".avi", ".mov"]:
                        detected_type = "timelapse"
                    else:
                        detected_type = "unknown"

                    if detected_type != file_type:
                        continue

                    # Look for thumbnail
                    thumbnail_path = None
                    if detected_type in ["timelapse", "prints", "gcode"]:
                        # Create thumbnail candidates relative to cache root
                        file_relative_path = file_path.relative_to(cache_root)
                        thumbnail_candidates = [
                            cache_root
                            / file_relative_path.parent
                            / (file_path.stem + ".jpg"),
                            cache_root
                            / file_relative_path.parent
                            / (file_path.stem + ".png"),
                            cache_root
                            / file_relative_path.parent
                            / (file_path.stem + ".jpeg"),
                        ]
                        for thumb_path in thumbnail_candidates:
                            if thumb_path.exists():
                                thumbnail_path = thumb_path  # Store the real path
                                break

                    # Format file size
                    size_bytes = stat.st_size
                    if size_bytes < 1024:
                        size_human = f"{size_bytes} B"
                    elif size_bytes < 1024 * 1024:
                        size_human = f"{size_bytes / 1024:.1f} KB"
                    elif size_bytes < 1024 * 1024 * 1024:
                        size_human = f"{size_bytes / (1024 * 1024):.1f} MB"
                    else:
                        size_human = f"{size_bytes / (1024 * 1024 * 1024):.1f} GB"

                    # Build API path relative to cache root (preserves subdirs like 'cache/')
                    api_path = f"{self.get_model().info.serial}/{file_path.relative_to(cache_root)}"
                    api_thumbnail_path = None
                    if thumbnail_path:
                        api_thumbnail_path = f"{self.get_model().info.serial}/{thumbnail_path.relative_to(cache_root)}"

                    file_info = {
                        "filename": file_path.name,
                        "path": api_path,
                        "type": detected_type,
                        "size": size_bytes,
                        "size_human": size_human,
                        "modified": datetime.fromtimestamp(stat.st_mtime).isoformat(),
                        "thumbnail_path": api_thumbnail_path,
                    }

                    files.append(file_info)

        # Sort by modification time (newest first)
        files.sort(key=lambda x: x["modified"], reverse=True)

        return files

    @staticmethod
    def _cache_sidecar_extensions(file_type: str) -> list[str]:
        if file_type == "prints":
            return [".jpg", ".jpeg", ".png", ".slice_info.config", ".gcode"]
        if file_type in ["gcode", "timelapse"]:
            return [".jpg", ".jpeg", ".png"]
        return []

    @staticmethod
    def _cache_part_patterns(file_type: str) -> list[str]:
        type_patterns = {
            "prints": ["*.3mf.part"],
            "gcode": ["*.gcode.part"],
            "timelapse": ["*.mp4.part", "*.avi.part", "*.mov.part"],
        }
        return type_patterns.get(file_type, [])

    @staticmethod
    def _cache_sidecar_paths(file_path: Path, file_type: str) -> list[Path]:
        return [
            file_path.with_suffix(extension)
            for extension in BambuDataUpdateCoordinator._cache_sidecar_extensions(
                file_type
            )
        ]

    async def delete_cached_file(self, relative_path: str) -> dict[str, Any]:
        """Delete one cached print model or timelapse and its sidecars."""
        if not isinstance(relative_path, str) or not relative_path:
            return {"success": False, "error": "Invalid file cache path"}

        cache_root = Path(self.get_file_cache_directory()).resolve()
        requested_path = Path(relative_path)
        if (
            requested_path.is_absolute()
            or ".." in requested_path.parts
            or not requested_path.parts
            or requested_path.parts[0] not in ("prints", "timelapse")
        ):
            return {"success": False, "error": "Invalid file cache path"}

        file_type = requested_path.parts[0]
        allowed_extensions = {
            "prints": {".3mf"},
            "timelapse": {".mp4", ".avi", ".mov"},
        }
        if requested_path.suffix.lower() not in allowed_extensions[file_type]:
            return {"success": False, "error": "Unsupported cached file type"}

        file_path = cache_root / requested_path
        try:
            file_path.resolve().relative_to(cache_root)
        except ValueError:
            return {"success": False, "error": "Invalid file cache path"}
        if not file_path.is_file():
            return {"success": False, "error": "Cached file not found"}

        paths = [
            file_path,
            *self._cache_sidecar_paths(file_path, file_type),
            Path(f"{file_path}.part"),
        ]
        deleted_count = 0
        try:
            for path in paths:
                if path.is_file():
                    path.unlink()
                    deleted_count += 1
        except OSError as err:
            LOGGER.error("Error deleting cached file %s: %s", file_path, err)
            return {"success": False, "error": str(err)}

        LOGGER.info("Deleted cached file %s (%d files)", file_path, deleted_count)
        return {"success": True, "deleted_count": deleted_count}

    async def clear_file_cache(self, file_type: str = "all") -> dict[str, Any]:
        """Clear the file cache."""
        cache_dir = self.get_file_cache_directory()
        if not cache_dir or not os.path.exists(cache_dir):
            return {
                "success": False,
                "error": "File cache not enabled or directory not found",
            }

        try:
            cache_path = Path(cache_dir)
            deleted_count = 0
            deleted_paths = set()

            def delete_path(file_path: Path) -> int:
                if file_path in deleted_paths:
                    return 0
                if not file_path.is_file():
                    return 0
                file_path.unlink()
                deleted_paths.add(file_path)
                return 1

            if file_type == "all":
                # Delete all files in cache directory
                for file_path in cache_path.rglob("*"):
                    deleted_count += delete_path(file_path)
            else:
                # Delete only specific file type
                type_patterns = {
                    "prints": ["*.3mf"],
                    "gcode": ["*.gcode"],
                    "timelapse": ["*.mp4", "*.avi", "*.mov"],
                }

                patterns = type_patterns.get(file_type, [])
                for pattern in patterns:
                    for file_path in cache_path.rglob(pattern):
                        deleted_count += delete_path(file_path)
                        for sidecar_path in self._cache_sidecar_paths(
                            file_path, file_type
                        ):
                            deleted_count += delete_path(sidecar_path)
                        deleted_count += delete_path(Path(f"{file_path}.part"))

                for pattern in self._cache_part_patterns(file_type):
                    for file_path in cache_path.rglob(pattern):
                        deleted_count += delete_path(file_path)

            return {
                "success": True,
                "deleted_count": deleted_count,
                "file_type": file_type,
            }

        except Exception as e:
            LOGGER.error(f"Error clearing file cache: {e}")
            return {"success": False, "error": str(e)}


def remove_legacy_filament_inventory_entity(
    hass: HomeAssistant, entry: ConfigEntry
) -> None:
    """Remove the former printer-owned Filament Inventory sensor during upgrade."""
    registry = er.async_get(hass)
    unique_id = f"{entry.data['serial']}_filament_inventory"
    entity_id = registry.async_get_entity_id("sensor", DOMAIN, unique_id)
    entity = registry.async_get(entity_id) if entity_id else None
    if entity is not None and entity.config_entry_id == entry.entry_id:
        registry.async_remove(entity.entity_id)
