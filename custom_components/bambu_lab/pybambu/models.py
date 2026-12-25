from __future__ import annotations

import asyncio
import copy
import ftplib
import html
import io
import json
import math
import os
import random
import re
import shutil
import threading
import time
import xml.etree.ElementTree as ElementTree
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from zipfile import ZipFile

from dateutil import parser, tz
from PIL import Image

from .air_purifier import AirPurifier
from .bambu_cloud import CloudAuthError
from .commands import (
    AIRDUCT_SET_MODE_TEMPLATE,
    BUZZER_SET_ALARM,
    BUZZER_SET_BEEPING,
    BUZZER_SET_SILENT,
    CHAMBER_LIGHT_2_OFF,
    CHAMBER_LIGHT_2_ON,
    CHAMBER_LIGHT_OFF,
    CHAMBER_LIGHT_ON,
    GET_VERSION,
    HEATBED_LIGHT_OFF,
    HEATBED_LIGHT_ON,
    PROMPT_SOUND_DISABLE,
    PROMPT_SOUND_ENABLE,
    SPEED_PROFILE_TEMPLATE,
    SWITCH_LIVEVIEW_CAMERA_TEMPLATE,
)
from .const import (
    AIRDUCT_MODES,
    AMS_2_PRO_MAX_DRYING_TEMPERATURE,
    AMS_2_PRO_TYPE,
    AMS_CONNECTED_NOZZLES,
    AMS_DRYING_BLOCKED_REASONS,
    AMS_DRYING_MODELS,
    AMS_DRYING_TYPES,
    AMS_FILAMENT_CHANGE_STEPS,
    AMS_MAX_DRYING_TEMPERATURE,
    AMS_PLACEHOLDER_SERIALS,
    AMS_STATUS_MAIN,
    AMS_STATUS_MAIN_ASSIST,
    AMS_STATUS_MAIN_FILAMENT_CHANGE,
    AMS_STATUS_MAIN_IDLE,
    GCODE_STATE_OPTIONS,
    HMS_STATUS_CODES,
    LASER_ENGRAVERS,
    LASER_TASK_TYPES,
    LIVEVIEW_CAMERAS,
    LOGGER,
    NOZZLE_SIDES,
    PRINT_TYPE_OPTIONS,
    RACK_AMS_DRYING_TYPES,
    RACK_AMS_MODULES,
    RACK_AMS_SLOT_COUNT,
    RACK_AMS_TYPES,
    SPEED_PROFILE,
    SWAPTEK_TOOL_COUNT,
    UNKNOWN_TRAY_LABEL,
    AMSTrayStateFlags,
    FansEnum,
    Features,
    Home_Flag_Values,
    Print_Flag3_Values,
    Print_Fun_Values,
    Printers,
    Stat_Flag_Values,
    TempEnum,
)
from .filament_colors import get_filament_color_name
from .media_sources import (
    Ftps990MediaSource,
    ProgressCallback,
    RemoteMediaError,
    RemoteMediaFile,
    RemoteMediaSource,
    Tcp6000MediaSource,
    canonical_storage,
    dedupe_remote_files,
    sort_newest_first,
    source_priority,
    storage_cache_segment,
)
from .utils import (
    ams_tray_spool_loaded,
    compare_version,
    fan_percentage,
    fan_percentage_to_gcode,
    get_current_stage,
    get_end_time,
    get_filament_name,
    get_HMS_error_text,
    get_HMS_module,
    get_HMS_severity,
    get_hw_version,
    get_ip_address_from_int,
    get_print_error_text,
    get_printer_type,
    get_speed_name,
    get_sw_version,
    get_upgrade_url,
    get_wiki_url_for_hms_error,
    search,
    set_temperature_to_gcode,
    upgrade_template,
)

# isort: split
from .model_metadata import StoredModelLookup, job_identity

# Seconds between get_version requests while the firmware version or the serial of an attached AMS
# is unknown. The delay doubles after each request up to the maximum.
VERSION_INFO_RETRY_MIN = 5
VERSION_INFO_RETRY_MAX = 300
# How many remote file names to log when no model candidate matches the running job.
MODEL_CANDIDATES_LOGGED = 40
# Minimum time between remote model download progress updates.
MODEL_DOWNLOAD_PROGRESS_INTERVAL = 10.0

# AMS HT units report ids from 128 up.
AMS_HT_FIRST_ID = 128
# Virtual slot ids of the external spools: 255 main, 254 deputy on dual nozzle printers.
EXTERNAL_SPOOL_AMS_IDS = (255, 254)
# Nozzle diameter to report when the printer has not sent one yet, in mm.
DEFAULT_NOZZLE_DIAMETER = 0.4


class Device:
    def __init__(self, client):
        self._client = client
        self.temperature = Temperature(client=client)
        self.lights = Lights(client=client)
        self.info = Info(client=client)
        self.upgrade = Upgrade(client=client)
        self.print_job = PrintJob(client=client)
        self.fans = Fans(client=client)
        self.speed = Speed(client=client)
        self.stage = StageAction()
        self.ams = AMSList(client=client)
        self.external_spool = [
            ExternalSpool(client=client, index=0),
            ExternalSpool(client=client, index=1),
        ]
        self.hms = HMSList(client=client)
        self.print_error = PrintError(client=client)
        self.camera = Camera(client=client)
        self.home_flag = HomeFlag(client=client)
        self.extruder = Extruder(client=client)
        self.extruder_tool = ExtruderTool(client=client)
        self.processing_2d = Processing2D(client=client)
        self.laser = LaserStatus(client=client)
        self.hotend_rack = HotendRack(client=client)
        self.track_switch = FilamentTrackSwitch(client=client)
        self.air_purifier = AirPurifier(client=client)
        self.push_all_data = None
        self.get_version_data = None
        self.chamber_image = ChamberImage(client=client)
        self.cover_image = CoverImage(client=client)
        self.pick_image = PickImage(client=client)
        self.print_fun = PrintFun(client=client)
        # (previous slot, new slot) of the last active tray change, each an (ams index, tray index) pair.
        self.last_active_tray_change = None
        self._last_active_slot = None
        self._missing_version_info: frozenset[str] = frozenset()
        self._version_info_retry_delay = VERSION_INFO_RETRY_MIN
        self._next_version_info_request_at = 0.0

    def print_update(self, data) -> bool:
        had_full_printer_data = self.has_full_printer_data
        previous_purifier_identity = self.air_purifier.identity
        previously_connected = self.air_purifier.connected
        send_event = False
        send_event = send_event | self.info.print_update(data=data)
        send_event = send_event | self.upgrade.print_update(data=data)
        send_event = send_event | self.print_job.print_update(data=data)
        send_event = send_event | self.lights.print_update(data=data)
        send_event = send_event | self.fans.print_update(data=data)
        send_event = send_event | self.speed.print_update(data=data)
        send_event = send_event | self.stage.print_update(data=data)
        send_event = send_event | self.extruder.print_update(
            data=data
        )  # Must be before the AMS and external spools and temperature
        send_event = send_event | self.temperature.print_update(data=data)
        send_event = send_event | self.ams.print_update(data=data)
        send_event = send_event | self.external_spool[0].print_update(data=data)
        send_event = send_event | self.external_spool[1].print_update(data=data)
        send_event = send_event | self.hms.print_update(data=data)
        send_event = send_event | self.print_error.print_update(data=data)
        send_event = send_event | self.camera.print_update(data=data)
        send_event = send_event | self.home_flag.print_update(data=data)
        send_event = send_event | self.print_fun.print_update(data=data)
        send_event = send_event | self.extruder_tool.print_update(data=data)
        send_event = send_event | self.processing_2d.print_update(data=data)
        if self.is_laser_engraver:
            send_event = send_event | self.laser.print_update(data=data)
        send_event = send_event | self.hotend_rack.print_update(data=data)
        send_event = send_event | self.track_switch.print_update(data=data)
        send_event = send_event | self.air_purifier.print_update(data=data)

        if data.get("command") == "push_status":
            if data.get("msg", 0) == 0:
                if self.push_all_data is None:
                    LOGGER.debug("Reached first push of all data.")
                self.push_all_data = data
                if not had_full_printer_data and self.has_full_printer_data:
                    self._client.callback("event_printer_ready")

        if (
            self.has_full_printer_data
            and self.air_purifier.connected is True
            and not self.air_purifier.ready
            and (previously_connected is not True or not had_full_printer_data)
        ):
            # A newly attached accessory needs a fresh serial number from get_version.
            self._client.publish(GET_VERSION)
        if (
            had_full_printer_data
            and self.air_purifier.identity
            and self.air_purifier.identity != previous_purifier_identity
        ):
            self._client.callback("event_printer_ready")

        self._request_missing_version_info()

        # Only notify Home Assistant when something actually changed. The printer pushes
        # status roughly once a second; without this gate every push forces all entities
        # to recompute and rewrite their state.
        if send_event:
            self._client.callback("event_printer_data_update")

        self._check_active_tray_change(had_full_printer_data)

    def _check_active_tray_change(self, had_full_printer_data: bool) -> None:
        """Fire event_active_tray_changed when the slot feeding the active nozzle changes.

        Called after the data update so the Active tray sensor already shows the new tray. The
        first full status only tells us the tray already in use, so it isn't a change.
        """
        if self.extruder.active_nozzle_index not in (0, 1):
            # 15 while switching nozzles (#1815): no nozzle is active, so there is no slot yet.
            return
        active_slot = self.ams.active_slot
        previous_slot = self._last_active_slot
        self._last_active_slot = active_slot
        if (
            had_full_printer_data
            and previous_slot is not None
            and active_slot != previous_slot
        ):
            self.last_active_tray_change = (previous_slot, active_slot)
            self._client.callback("event_active_tray_changed")

    def _request_missing_version_info(self) -> None:
        """Ask for version info again while the firmware version or the serial of an AMS is unknown.

        The printer only sends version info when asked, and the request made on connect can be
        answered before the printer has finished starting up (#2033) or before an AMS has been
        identified or attached (#1831). Entities are only set up once the firmware version is known,
        and an AMS without a serial gets none, so they would stay missing until something else
        requests it.
        """
        missing = {
            f"AMS {index}" for index, ams in self.ams.data.items() if not ams.serial
        }
        if not self.has_firmware_version:
            missing.add("firmware")
        now = time.monotonic()
        if missing != self._missing_version_info:
            self._missing_version_info = frozenset(missing)
            self._version_info_retry_delay = VERSION_INFO_RETRY_MIN
            # Until the first reply, the request made on connect is still outstanding.
            is_first_reply_pending = self.get_version_data is None
            self._next_version_info_request_at = now + (
                VERSION_INFO_RETRY_MIN if is_first_reply_pending else 0
            )
        if not missing or now < self._next_version_info_request_at:
            return

        LOGGER.debug(f"Requesting missing version info: {sorted(missing)}")
        self._next_version_info_request_at = now + self._version_info_retry_delay
        next_delay = min(self._version_info_retry_delay * 2, VERSION_INFO_RETRY_MAX)
        if (
            not self.has_firmware_version
            and self._version_info_retry_delay < next_delay == VERSION_INFO_RETRY_MAX
        ):
            LOGGER.warning(
                "The printer has not reported its firmware version, so its entities can't be set up yet."
            )
        self._version_info_retry_delay = next_delay
        self._client.publish(GET_VERSION)

    @property
    def has_firmware_version(self) -> bool:
        return self.info.sw_ver != "unknown"

    @property
    def has_full_printer_data(self):
        # A printer that is still starting up can send version info without its firmware version.
        # Feature checks need that version, so such a reply doesn't count.
        return (
            (self.push_all_data is not None)
            and (self.get_version_data is not None)
            and self.has_firmware_version
        )

    @property
    def ams_identities_resolved(self) -> bool:
        """True when the serial of every AMS the printer reports is known.

        Version payloads can arrive with a blank serial, and the first status push may not
        include the AMS block. Until both are complete, a registered AMS missing from our
        data has not been shown to be gone.
        """
        if not self.has_full_printer_data or "ams" not in self.push_all_data:
            return False
        return all(ams.serial for ams in self.ams.data.values())

    def info_update(self, data):
        had_full_printer_data = self.has_full_printer_data
        previous_purifier_identity = self.air_purifier.identity
        self.info.info_update(data=data)
        self.home_flag.info_update(data=data)
        ams_info_changed = self.ams.info_update(data=data)
        purifier_info_changed = self.air_purifier.info_update(data=data)

        if data.get("command") == "get_version":
            if self.get_version_data is None:
                LOGGER.debug("Reached first push of version data.")
            self.get_version_data = data
            send_ready_event = not had_full_printer_data and self.has_full_printer_data
            if (
                send_ready_event
                and self.air_purifier.connected is True
                and not self.air_purifier.ready
            ):
                # The initial version response may precede accessory identification.
                self._client.publish(GET_VERSION)
            if send_ready_event:
                self._client.callback("event_printer_ready")
            elif had_full_printer_data and (
                ams_info_changed
                or (
                    purifier_info_changed
                    and self.air_purifier.identity
                    and self.air_purifier.identity != previous_purifier_identity
                )
            ):
                # A later get_version response can fill in AMS identity metadata that was
                # missing during initial startup. Re-run entity setup so placeholder AMS
                # entries are replaced with entities using the real serial/model.
                self._client.callback("event_printer_ready")

    def observe_system_command(self, data):
        if data.get("command") == "ledctrl" and data.get("led_node") == "heatbed_light":
            self.lights.observe_system_command(data)

    def supports_feature(self, feature):
        a1_printers = {Printers.A1, Printers.A1MINI}
        a2_printers = {Printers.A2L}
        h2_printers = {Printers.H2C, Printers.H2D, Printers.H2DPRO, Printers.H2S}
        h3_printers = {Printers.H3C}
        p1_printers = {Printers.P1P, Printers.P1S}
        p2_printers = {Printers.P2S}
        p3_printers = {Printers.P3C}
        x1_printer = {Printers.X1, Printers.X1C}
        x1e_printer = {Printers.X1E}  # Firmware versioning is independent of X1/X1C.
        x2_printers = {Printers.X2D}

        swaptek_printers = h3_printers | p3_printers
        dual_nozzle_printers = {
            Printers.H2C,
            Printers.H2D,
            Printers.H2DPRO,
            Printers.X2D,
        }

        model = self.info.device_type

        if model in LASER_ENGRAVERS:
            # None of the printer features apply to a laser, and the ones that default to True
            # for unknown models (fans, AMS commands) would add controls to it.
            return False

        # First check known early feature check scenarios. These are features that can be checked as part of
        # processing the mqtt payload and so may be called before full initialization is complete as it processes
        # the very first payload.
        if feature == Features.CAMERA_RTSP:
            return model in (
                h2_printers
                | h3_printers
                | p3_printers
                | p2_printers
                | x1_printer
                | x1e_printer
                | x2_printers
            )
        elif feature == Features.CAMERA_IMAGE:
            return model in (a1_printers | a2_printers | p1_printers)
        elif feature == Features.SUPPORTS_EARLY_FTP_DOWNLOAD:
            return model in (a1_printers | a2_printers | p1_printers | p2_printers)

        # Now check that we have a version. All tests after this are expected to only be called after the
        # first full set of data from the printer has been received and so version will be available.
        if self.info.sw_ver == "unknown":
            LOGGER.error(
                f"supports_feature queried for {feature} before printer firmware version is known."
            )
            return False

        # All following features should only be every checked after full initialization data is available.
        if feature == Features.AUX_FAN:
            return model not in (a1_printers | a2_printers)
        elif feature == Features.SWAPPED_AUX_FAN:
            # aux fan is on right, secondary on left (if present)
            return model in (h3_printers | p2_printers | p3_printers)
        elif feature == Features.CHAMBER_FAN:
            # The P1P may not have a fan but we don't have a perfectly reliable way to detect that. The p1s upgrade
            # flag would largely be good though but not accessible here.
            return model not in (a1_printers | a2_printers)
        elif feature == Features.CHAMBER_TEMPERATURE:
            return model in (
                h2_printers
                | h3_printers
                | p3_printers
                | p2_printers
                | x1_printer
                | x1e_printer
                | x2_printers
            )
        elif feature == Features.AMS:
            return len(self.ams.data) != 0
        elif feature == Features.K_VALUE:
            return model in (a1_printers | a2_printers | p1_printers)
        elif feature == Features.AMS_TEMPERATURE:
            if model in a1_printers:
                return self.supports_sw_version("01.06.10.33")
            if model in p1_printers:
                return self.supports_sw_version("01.07.50.18")
            return True
        elif feature == Features.AIRDUCT_MODE:
            return model in (
                h2_printers | h3_printers | p2_printers | p3_printers | x2_printers
            )
        elif feature == Features.HYBRID_MODE_BLOCKS_CONTROL:
            if model in p1_printers:
                # Not sure what the first version that did this was. At least this - could be earlier.
                return self.supports_sw_version("01.07.00.00")
            # Only the P1 firmware did this as far as I know. Not the A1.
            return False
        elif feature == Features.DOOR_SENSOR:
            if model in (
                h2_printers | h3_printers | p3_printers | p2_printers | x2_printers
            ):
                return True
            if model in x1e_printer:
                return self.supports_sw_version("01.01.02.00")
            if model in x1_printer:
                return self.supports_sw_version("01.07.00.00")
            return False
        elif feature == Features.TOP_COVER_SENSOR:
            # Top glass cover sensor confirmed on the H2C (issue #1805). Assumed common to the H2 series.
            return model in h2_printers
        elif feature == Features.AMS_READ_RFID_COMMAND:
            if model in swaptek_printers:
                return False
            if model in a1_printers:
                return self.supports_sw_version("01.06.00.00")
            if model in p1_printers:
                return self.supports_sw_version("01.08.01.00")
            if model in x1e_printer:
                # Do not know if the X1E supports this, or at what version support was added.
                return False
            if model in x1_printer:
                return self.supports_sw_version("01.09.00.00")
            return True
        elif feature == Features.AMS_FILAMENT_REMAINING:
            if model in a1_printers:
                # Technically this is not the AMS Lite but that's currently tied to only these printer types.
                # This needs fixing now the A1 printers support the other AMS models.
                return self.supports_sw_version("01.06.10.33")
            return True
        elif feature == Features.PROMPT_SOUND:
            if model in (
                a1_printers
                | a2_printers
                | h2_printers
                | h3_printers
                | p3_printers
                | p2_printers
                | x2_printers
            ):
                return not self.print_fun.mqtt_signature_required
            return False
        elif feature == Features.AMS_SWITCH_COMMAND:
            if model in swaptek_printers:
                return False
            if model in p1_printers:
                return self.supports_sw_version("01.02.99.10")
            if model in x1e_printer:
                # Do not know if the X1E supports this, or at what version support was added.
                return False
            if model in x1_printer:
                return self.supports_sw_version("01.05.06.01")
            return True
        elif feature == Features.AMS_HUMIDITY:
            if model in a1_printers:
                return self.supports_sw_version("01.06.10.33")
            if model in p1_printers:
                return self.supports_sw_version("01.07.50.18")
            if model in x1e_printer:
                # Do not know if the X1E supports this, or at what version support was added.
                return False
            if model in x1_printer:
                return self.supports_sw_version("01.08.50.18")
            return True
        elif feature == Features.AMS_DRYING:
            if model in a1_printers:
                return self.supports_sw_version("01.06.10.33")
            if model in p1_printers:
                return self.supports_sw_version("01.07.50.18")
            if model in x1e_printer:
                # Do not know if the X1E supports this, or at what version support was added.
                return False
            if model in x1_printer:
                return self.supports_sw_version("01.08.50.18")
            return True
        elif feature == Features.AMS_REMOTE_DRYING:
            # A1 and P1 printers acknowledge the drying command but ignore it unless "fun2"
            # advertises it. Others, such as the X1C, can start drying without the flag.
            if model in (a1_printers | p1_printers):
                return self.print_fun.remote_drying_advertised
            return True
        elif feature == Features.AMS_DRYING_SETTINGS:
            if model in p2_printers:
                return self.supports_sw_version("01.01.50.40")
            if model == Printers.H2C:
                return self.supports_sw_version("01.01.50.00")
            if model in h2_printers:
                return True  # Don't know what version it was added to H2S and H2D and H2D Pro
            if model in swaptek_printers:
                return True
            if model in x2_printers:
                return True  # Seen on X2D 01.03.00.00, version it was added is unknown
            return False
        elif feature == Features.CHAMBER_LIGHT_2:
            return model in h2_printers
        elif feature == Features.DUAL_NOZZLES:
            return model in dual_nozzle_printers
        elif feature == Features.EXTRUDER_TOOL:
            return model in (h2_printers | h3_printers | x2_printers)
        elif feature == Features.MQTT_ENCRYPTION_FIRMWARE:
            if model in a1_printers:
                return self.supports_sw_version("01.05.00.00")
            if model in (Printers.H2D, Printers.H2DPRO):
                return self.supports_sw_version("01.01.00.00")
            if model in p1_printers:
                return self.supports_sw_version("01.08.02.00")
            if model in x1e_printer:
                # Do not know if the X1E requires this, or at what version support was added.
                return False
            if model in x1_printer:
                return self.supports_sw_version("01.08.50.32")
            return True
        elif feature == Features.FIRE_ALARM_BUZZER:
            return model in h2_printers
        elif feature == Features.HEATBED_LIGHT:
            return model in (h2_printers | h3_printers)
        elif feature == Features.SECONDARY_AUX_FAN:
            return model in (h3_printers | p3_printers | p2_printers | x2_printers)
        elif feature == Features.HOTEND_RACK:
            return (
                model in (Printers.H2C, *swaptek_printers)
                and len(self.hotend_rack.hotends) > 0
            )
        elif feature == Features.ACTIVE_CHAMBER_HEATER:
            return model in (x1e_printer | h2_printers | h3_printers | x2_printers)
        return False

    def supports_sw_version(self, version: str) -> bool:
        if compare_version(self.info.sw_ver, "99.0.0.0") >= 0:
            # This is an X1+ firmware version. Treat it as 01.08.02.00.
            return compare_version("01.08.02.00", version) >= 0
        return compare_version(self.info.sw_ver, version) >= 0

    @property
    def is_laser_engraver(self) -> bool:
        return self.info.device_type in LASER_ENGRAVERS

    @property
    def is_core_xy(self) -> bool:
        return (
            self.info.device_type != Printers.A1
            and self.info.device_type != Printers.A1MINI
            and self.info.device_type != Printers.A2L
        )


@dataclass
class Lights:
    """Return all light related info"""

    chamber_light: str
    chamber_light2: str
    chamber_light_override: str
    chamber_light2_override: str
    heatbed_light: str
    work_light: str

    def __init__(self, client):
        self._client = client
        self.chamber_light = "unknown"
        self.chamber_light2 = "unknown"
        self.heatbed_light = "unknown"
        self.work_light = "unknown"
        self.chamber_light_override = ""
        self.chamber_light2_override = ""

    @property
    def is_chamber_light_on(self):
        return self.chamber_light == "on" or self.chamber_light2 == "on"

    @property
    def is_heatbed_light_on(self) -> bool | None:
        if self.heatbed_light == "unknown":
            return None
        return self.heatbed_light == "on"

    def print_update(self, data) -> bool:
        old_data = f"{self.__dict__}"

        # "lights_report": [
        #     {
        #         "node": "chamber_light",
        #         "mode": "on"
        #     },
        #     {
        #         "node": "work_light",  # X1 only
        #         "mode": "flashing"
        #     }
        # ],

        chamber_light = search(
            data.get("lights_report", []),
            lambda x: x.get("node", "") == "chamber_light",
            {"mode": self.chamber_light},
        ).get("mode")
        if self.chamber_light_override != "":
            if self.chamber_light_override == chamber_light:
                self.chamber_light_override = ""
        else:
            self.chamber_light = chamber_light

        chamber_light2 = search(
            data.get("lights_report", []),
            lambda x: x.get("node", "") == "chamber_light2",
            {"mode": self.chamber_light2},
        ).get("mode")
        if self.chamber_light2_override != "":
            if self.chamber_light2_override == chamber_light2:
                self.chamber_light2_override = ""
        else:
            self.chamber_light2 = chamber_light2

        self.work_light = search(
            data.get("lights_report", []),
            lambda x: x.get("node", "") == "work_light",
            {"mode": self.work_light},
        ).get("mode")

        # Currently, the status of headbed light is not available (even switching it using printer UI shows an
        #   error in MQTT: "did not find the valid led: heatbed_light"). Therefore, it is initially in an unknown state.

        return old_data != f"{self.__dict__}"

    def observe_system_command(self, data):
        # State can be inferred from system->command = ledctrl, but the initial state is still not known.
        # Even printer UI causes such a message to be sent as the "command execution result".
        if data.get("led_node") == "heatbed_light":
            self.heatbed_light = data.get("led_mode")
        # Should be replaced with proper reading in print_update once fixed in the actual firmware

    def TurnChamberLightOn(self):
        self.chamber_light = "on"
        self.chamber_light_override = "on"
        self._client.callback("event_light_update")
        self._client.publish(CHAMBER_LIGHT_ON)
        if self._client._device.supports_feature(Features.CHAMBER_LIGHT_2):
            self._client.publish(CHAMBER_LIGHT_2_ON)

    def TurnChamberLightOff(self):
        self.chamber_light = "off"
        self.chamber_light_override = "off"
        self._client.callback("event_light_update")
        self._client.publish(CHAMBER_LIGHT_OFF)
        if self._client._device.supports_feature(Features.CHAMBER_LIGHT_2):
            self._client.publish(CHAMBER_LIGHT_2_OFF)

    def TurnHeatbedLightOn(self):
        self.heatbed_light = "on"
        self._client.callback("event_light_update")
        self._client.publish(HEATBED_LIGHT_ON)

    def TurnHeatbedLightOff(self):
        self.heatbed_light = "off"
        self._client.callback("event_light_update")
        self._client.publish(HEATBED_LIGHT_OFF)


@dataclass
class Camera:
    """Return camera related info"""

    recording: str
    resolution: str
    rtsp_url: str
    timelapse: str
    current_liveview: int | None
    support_liveview_cams: list
    _fired_camera_disabled_event: bool

    def __init__(self, client):
        self._client = client
        self.recording = ""
        self.resolution = ""
        self.rtsp_url = None
        self.timelapse = ""
        self.current_liveview = None
        self.support_liveview_cams = []
        self._fired_camera_disabled_event = False

    def print_update(self, data) -> bool:
        old_data = f"{self.__dict__}"

        # "ipcam": {
        #   "ipcam_dev": "1",
        #   "ipcam_record": "enable",
        #   "mode_bits": 2,
        #   "resolution": "1080p",
        #   "rtsp_url": "rtsps://192.168.1.64/streaming/live/1",
        #   "timelapse": "disable",
        #   "tutk_server": "disable"
        # }

        self.timelapse = (data.get("ipcam") or {}).get("timelapse", self.timelapse)
        self.recording = (data.get("ipcam") or {}).get("ipcam_record", self.recording)
        self.resolution = (data.get("ipcam") or {}).get("resolution", self.resolution)
        self.rtsp_url = (data.get("ipcam") or {}).get("rtsp_url", self.rtsp_url)
        self._update_liveview_cameras(data.get("ipcam") or {})
        if self.rtsp_url == "disable":
            if self._client._enable_camera and not self._fired_camera_disabled_event:
                self._fired_camera_disabled_event = True
                self._client.callback("event_printer_live_view_disabled")
        elif self.rtsp_url and self._fired_camera_disabled_event:
            # The user turned LAN Only Liveview back on. Let the integration clear the
            # repair issue and restart the camera without needing a reload.
            self._fired_camera_disabled_event = False
            self._client.callback("event_printer_live_view_enabled")

        return old_data != f"{self.__dict__}"

    def _update_liveview_cameras(self, ipcam: dict):
        # "ipcam": {
        #   "current_liveview": 4,
        #   "support_liveview_cams": [4, 5],
        #   ...
        # }
        current = ipcam.get("current_liveview", self.current_liveview)
        if current is None or (
            isinstance(current, int) and not isinstance(current, bool)
        ):
            self.current_liveview = current
        cams = ipcam.get("support_liveview_cams")
        if isinstance(cams, list):
            self.support_liveview_cams = [
                cam
                for cam in cams
                if isinstance(cam, int) and not isinstance(cam, bool)
            ]

    @property
    def liveview_camera(self) -> str | None:
        """The camera feeding the live view ("main" or "birdseye"), or None if not reported."""
        return LIVEVIEW_CAMERAS.get(self.current_liveview)

    @property
    def liveview_camera_options(self) -> list[str]:
        """The known cameras the printer says it can show in the live view, in id order."""
        return [
            LIVEVIEW_CAMERAS[cam]
            for cam in sorted(set(self.support_liveview_cams))
            if cam in LIVEVIEW_CAMERAS
        ]

    @property
    def supports_liveview_switch(self) -> bool:
        """True when the printer has more than one known camera to show."""
        return len(self.liveview_camera_options) > 1

    def set_liveview_camera(self, option: str):
        """Switch the live view to the named camera, if the printer has it."""
        camera_id = next((k for k, v in LIVEVIEW_CAMERAS.items() if v == option), None)
        if camera_id is None or camera_id not in self.support_liveview_cams:
            LOGGER.error(f"Live view camera '{option}' isn't available on this printer")
            return
        command = {
            "camera": {
                **SWITCH_LIVEVIEW_CAMERA_TEMPLATE["camera"],
                "camera_id": camera_id,
            }
        }
        self._client.publish(command)


# While nothing is heating, the printer reports ambient temperatures that flip
# by ±1°C every few seconds. Forwarding every flip floods the Home Assistant
# recorder (#2228), so when idle we only report a change of at least
# IDLE_TEMP_DEADBAND, or any change once IDLE_TEMP_REFRESH has passed since the
# sensor was last reported. While heating, every change is reported.
IDLE_TEMP_DEADBAND = 2
IDLE_TEMP_REFRESH = timedelta(minutes=10)


@dataclass
class Temperature:
    """Return all temperature related info"""

    bed_temp: int
    target_bed_temp: int
    chamber_temp: int
    nozzle_temps: dict
    target_nozzle_temps: dict

    def __init__(self, client):
        self._client = client
        self.bed_temp = 0
        self.target_bed_temp = 0
        self.chamber_temp = 0
        self.target_chamber_temp = 0
        self.nozzle_temps = {0: 0, 1: 0, 15: 0}
        self.target_nozzle_temps = {0: 0, 1: 0, 15: 0}
        self._temp_reported_at = {}

    def _mounted_printtool(self):
        """The PrintTool on a Swaptek carriage once its temperature is known, else None.

        After a tool change the P3C's extruder block can describe the PrintTool that was
        just parked for a while, as it cools to standby (#2490). The rack reports every
        tool's own temperature, so the mounted tool's entry is the reliable source.
        """
        rack = self._client._device.hotend_rack
        if not rack.is_swaptek or rack.mounted_slot_id is None:
            return None
        tool = rack.hotends.get(rack.mounted_slot_id)
        if tool is None or tool.temperature is None:
            return None
        return tool

    @property
    def active_nozzle_temperature(self):
        tool = self._mounted_printtool()
        if tool is not None:
            return tool.temperature
        active_nozzle = self._client._device.extruder.active_nozzle_index
        return self.nozzle_temps[active_nozzle]

    @property
    def active_nozzle_target_temperature(self):
        tool = self._mounted_printtool()
        if tool is not None:
            return tool.target_temperature
        active_nozzle = self._client._device.extruder.active_nozzle_index
        return self.target_nozzle_temps[active_nozzle]

    @property
    def left_nozzle_temperature(self):
        return self.nozzle_temps[1]

    @property
    def left_nozzle_target_temperature(self):
        return self.target_nozzle_temps[1]

    @property
    def right_nozzle_temperature(self):
        return self.nozzle_temps[0]

    @property
    def right_nozzle_target_temperature(self):
        return self.target_nozzle_temps[0]

    def _is_heating(self) -> bool:
        return (
            self.target_bed_temp > 0
            or self.target_chamber_temp > 0
            or any(target > 0 for target in self.target_nozzle_temps.values())
        )

    def _debounce(
        self, key: str, previous: int, current: int, heating: bool, now: datetime
    ) -> int:
        """Return the value to report for one sensor, suppressing idle ±1°C noise."""
        if current == previous:
            return current
        last_reported = self._temp_reported_at.get(key)
        if (
            heating
            or last_reported is None
            or abs(current - previous) >= IDLE_TEMP_DEADBAND
            or now - last_reported >= IDLE_TEMP_REFRESH
        ):
            self._temp_reported_at[key] = now
            return current
        return previous

    def _apply_idle_deadband(
        self, previous_bed: int, previous_chamber: int, previous_nozzles: dict
    ) -> None:
        heating = self._is_heating()
        now = datetime.now()
        self.bed_temp = self._debounce("bed", previous_bed, self.bed_temp, heating, now)
        self.chamber_temp = self._debounce(
            "chamber", previous_chamber, self.chamber_temp, heating, now
        )
        for index, previous in previous_nozzles.items():
            self.nozzle_temps[index] = self._debounce(
                f"nozzle_{index}", previous, self.nozzle_temps[index], heating, now
            )

    def print_update(self, data) -> bool:
        old_data = f"{self.__dict__}"
        previous_bed = self.bed_temp
        previous_chamber = self.chamber_temp
        previous_nozzles = dict(self.nozzle_temps)

        # New firmware puts bed temperature in two different places. Low word is current value. High word is the target.
        # "device": {
        #     "bed": {
        #       "info": {
        #         "temp": 6553700
        #       },
        #       "state": 2
        #     },
        #     "bed_temp": 6553700,

        bed_temp = (
            data.get("device", {}).get("bed", {}).get("info", {}).get("temp", None)
        )
        if bed_temp is not None:
            self.bed_temp = bed_temp & 0xFFFF
            self.target_bed_temp = (bed_temp >> 16) & 0xFFFF
        else:
            self.bed_temp = round(data.get("bed_temper", self.bed_temp))
            # Bambu Studio floors the value so match it.
            self.target_bed_temp = math.floor(
                data.get("bed_target_temper", self.target_bed_temp)
            )

        # New firmware puts the chamber temperature in a different place.
        # "device": {
        #     "ctc": {
        #       "info": {
        #         "temp": 43
        #       },
        #       "state": 0
        #     },
        chamber_temp = (
            data.get("device", {}).get("ctc", {}).get("info", {}).get("temp", None)
        )
        if chamber_temp is not None:
            self.chamber_temp = chamber_temp & 0xFFFF
            self.target_chamber_temp = (chamber_temp >> 16) & 0xFFFF
        else:
            self.chamber_temp = round(data.get("chamber_temper", self.chamber_temp))

        # H2D has two nozzles in the extruder data block.
        # "extruder": {
        #   "info": [
        #     {
        #       ...
        #       "id": 0,
        #       "snow": 259,    // bottom 4 bits is tray, remainder is ams index - not sure about ams HT 128+ though
        #       "temp": 14418140 // low word is current, high word is target
        #     },
        #     {
        #       ...
        #       "id": 1,
        #       "snow": 3,      // bottom 4 bits is tray, remainder is ams index - not sure about ams HT 128+ though
        #       "temp": 5767327  // low word is current, high word is target
        #     }
        #   ],
        #   "state": 2 // low 4 bits is count of extruders; active extruder is next 4 bits
        # },
        extruder_data = data.get("device", {}).get("extruder", {}).get("info")
        if extruder_data is not None:
            for entry in extruder_data:
                if entry.get("id") in (0, 1):
                    if "temp" in entry:
                        self.nozzle_temps[entry["id"]] = entry["temp"] & 0xFFFF
                        self.target_nozzle_temps[entry["id"]] = (
                            entry["temp"] >> 16
                        ) & 0xFFFF
        elif not self._client._device.supports_feature(Features.DUAL_NOZZLES):
            # Legacy single-extruder payload: only trust it for genuinely single-nozzle
            # printers. On dual-nozzle machines (H2C/H2D/H2DPRO/X2D) these top-level keys
            # report whichever nozzle is currently active, so applying them to index 0
            # stomps the right nozzle's real (idle) temperature with the left nozzle's.
            self.nozzle_temps[0] = round(
                data.get("nozzle_temper", self.nozzle_temps[0])
            )
            self.target_nozzle_temps[0] = round(
                data.get("nozzle_target_temper", self.target_nozzle_temps[0])
            )

        self._apply_idle_deadband(previous_bed, previous_chamber, previous_nozzles)

        return old_data != f"{self.__dict__}"

    def set_target_temp(self, temp: TempEnum, temperature: int):
        command = set_temperature_to_gcode(
            temp, temperature, self._client._device.info.device_type
        )

        # if type == TempEnum.HEATBED:
        #     self.bed_temp = temperature
        # elif type == TempEnum.NOZZLE:
        #     self.nozzle_temp = temperature

        LOGGER.debug(command)
        self._client.publish(command)

        self._client.callback("event_printer_data_update")


@dataclass
class Fans:
    """Return all fan related info"""

    _aux_fan_speed_percentage: int
    _aux_fan_speed: int
    _aux_fan_speed_override: int
    _aux_fan_speed_override_time: datetime
    _chamber_fan_speed_percentage: int
    _chamber_fan_speed: int
    _chamber_fan_speed_override: int
    _chamber_fan_speed_override_time: datetime
    _cooling_fan_speed_percentage: int
    _cooling_fan_speed: int
    _cooling_fan_speed_override: int
    _cooling_fan_speed_override_time: datetime
    _heatbreak_fan_speed_percentage: int
    _heatbreak_fan_speed: int
    _secondary_aux_fan_speed_percentage: int
    _secondary_aux_fan_speed: int
    _secondary_aux_fan_speed_override: int
    _secondary_aux_fan_speed_override_time: datetime

    # Mapping of airduct part IDs to their corresponding FansEnum
    _AIRDUCT_PART_TO_FAN = {
        16: FansEnum.PART_COOLING,
        32: FansEnum.AUXILIARY,
        48: FansEnum.CHAMBER,
        160: FansEnum.SECONDARY_AUXILIARY,
    }

    def __init__(self, client):
        self._client = client
        self._aux_fan_speed_percentage = 0
        self._aux_fan_speed = 0
        self._aux_fan_speed_override = 0
        self._aux_fan_speed_override_time = None
        self._chamber_fan_speed_percentage = 0
        self._chamber_fan_speed = 0
        self._chamber_fan_speed_override = 0
        self._chamber_fan_speed_override_time = None
        self._cooling_fan_speed_percentage = 0
        self._cooling_fan_speed = 0
        self._cooling_fan_speed_override = 0
        self._cooling_fan_speed_override_time = None
        self._heatbreak_fan_speed_percentage = 0
        self._heatbreak_fan_speed = 0
        self._secondary_aux_fan_speed_percentage = 0
        self._secondary_aux_fan_speed = 0
        self._secondary_aux_fan_speed_override = 0
        self._secondary_aux_fan_speed_override_time = None
        self._ams3h_chamber_fan_speed_percentage = None
        self._airduct_mode = None
        self._airduct_modes = {}
        # FansEnum -> True once the fan's airduct part has been observed.
        self._airduct_percentage_seen = {fan: False for fan in FansEnum}

    def _update_fan_percentage_from_airduct(self, fan_enum: FansEnum, percentage: int):
        """Update the fan percentage field and mark it as seen from airduct."""
        if fan_enum == FansEnum.PART_COOLING:
            self._cooling_fan_speed_percentage = percentage
        elif fan_enum == FansEnum.AUXILIARY:
            self._aux_fan_speed_percentage = percentage
        elif fan_enum == FansEnum.CHAMBER:
            self._chamber_fan_speed_percentage = percentage
        elif fan_enum == FansEnum.SECONDARY_AUXILIARY:
            self._secondary_aux_fan_speed_percentage = percentage
        elif fan_enum == FansEnum.HEATBREAK:
            self._heatbreak_fan_speed_percentage = percentage
        # else: AMS3H_CHAMBER is handled separately
        self._airduct_percentage_seen[fan_enum] = True

    def print_update(self, data) -> bool:
        old_data = f"{self.__dict__}"

        self._aux_fan_speed = data.get("big_fan1_speed", self._aux_fan_speed)
        if not self._airduct_percentage_seen[FansEnum.AUXILIARY]:
            self._aux_fan_speed_percentage = fan_percentage(self._aux_fan_speed)
        if self._aux_fan_speed_override_time is not None:
            delta = datetime.now() - self._aux_fan_speed_override_time
            if delta.seconds > 5:
                self._aux_fan_speed_override_time = None
        self._chamber_fan_speed = data.get("big_fan2_speed", self._chamber_fan_speed)
        if not self._airduct_percentage_seen[FansEnum.CHAMBER]:
            self._chamber_fan_speed_percentage = fan_percentage(self._chamber_fan_speed)
        if self._chamber_fan_speed_override_time is not None:
            delta = datetime.now() - self._chamber_fan_speed_override_time
            if delta.seconds > 5:
                self._chamber_fan_speed_override_time = None
        self._cooling_fan_speed = data.get("cooling_fan_speed", self._cooling_fan_speed)
        if not self._airduct_percentage_seen[FansEnum.PART_COOLING]:
            self._cooling_fan_speed_percentage = fan_percentage(self._cooling_fan_speed)
        if self._cooling_fan_speed_override_time is not None:
            delta = datetime.now() - self._cooling_fan_speed_override_time
            if delta.seconds > 5:
                self._cooling_fan_speed_override_time = None
        self._heatbreak_fan_speed = data.get(
            "heatbreak_fan_speed", self._heatbreak_fan_speed
        )
        if not self._airduct_percentage_seen[FansEnum.HEATBREAK]:
            self._heatbreak_fan_speed_percentage = fan_percentage(
                self._heatbreak_fan_speed
            )
        airduct = data.get("device", {}).get("airduct", {}) or {}
        if "modeCur" in airduct:
            self._airduct_mode = airduct["modeCur"]
        for mode in airduct.get("modeList") or []:
            if (
                isinstance(mode, dict)
                and "modeId" in mode
                and isinstance(mode.get("ctrl"), list)
            ):
                self._airduct_modes[mode["modeId"]] = mode
        airduct_parts = airduct.get("parts")
        if airduct_parts:
            # Process all parts in the airduct payload
            for part in airduct_parts:
                fan_enum = self._AIRDUCT_PART_TO_FAN.get(part.get("id"))
                state = part.get("state")
                if fan_enum is not None and state is not None:
                    self._update_fan_percentage_from_airduct(fan_enum, state)

            # Handle AMS3H chamber fan (id 240) separately
            chamber_part = next(
                (item for item in airduct_parts if item.get("id") == 240), None
            )
            if chamber_part is not None:
                state = chamber_part.get("state")
                if type(state) is int and state >= 0 and (state & 0xFF) <= 100:
                    self._ams3h_chamber_fan_speed_percentage = state & 0xFF
        if self._secondary_aux_fan_speed_override_time is not None:
            delta = datetime.now() - self._secondary_aux_fan_speed_override_time
            if delta.seconds > 5:
                self._secondary_aux_fan_speed_override_time = None

        return old_data != f"{self.__dict__}"

    def set_fan_speed(self, fan: FansEnum, percentage: int) -> bool:
        """Set fan speed"""
        if fan == FansEnum.AMS3H_CHAMBER:
            if not self.ams3h_chamber_fan_controllable or not 0 <= percentage <= 100:
                return False
            percentage = round(percentage / 10) * 10
            return bool(
                self._client.publish(
                    {
                        "print": {
                            "command": "set_fan",
                            "sequence_id": "0",
                            "fan_index": 15,
                            "speed": percentage,
                        }
                    }
                )
            )
        percentage = round(percentage / 10) * 10
        if (
            fan == FansEnum.SECONDARY_AUXILIARY
            and percentage > 0
            and self.secondary_aux_fan_locked_off
        ):
            return False
        command = fan_percentage_to_gcode(fan, percentage)

        # Do not report a local override when the broker rejected the publish.
        if not self._client.publish(command):
            return False

        if fan == FansEnum.PART_COOLING:
            self._cooling_fan_speed_override = percentage
            self._cooling_fan_speed_override_time = datetime.now()
        elif fan == FansEnum.AUXILIARY:
            self._aux_fan_speed_override = percentage
            self._aux_fan_speed_override_time = datetime.now()
        elif fan == FansEnum.CHAMBER:
            self._chamber_fan_speed_override = percentage
            self._chamber_fan_speed_override_time = datetime.now()
        elif fan == FansEnum.SECONDARY_AUXILIARY:
            self._secondary_aux_fan_speed_override = percentage
            self._secondary_aux_fan_speed_override_time = datetime.now()

        self._client.callback("event_printer_data_update")
        return True

    @property
    def ams3h_chamber_fan_controllable(self) -> bool:
        mode = self._airduct_modes.get(self._airduct_mode, {})
        return 240 in (mode.get("ctrl") or []) and 240 not in (mode.get("off") or [])

    @property
    def secondary_aux_fan_locked_off(self) -> bool:
        """True when the current airduct mode keeps the fan off, e.g. heating mode on the P2S."""
        mode = self._airduct_modes.get(self._airduct_mode, {})
        return 160 in (mode.get("off") or [])

    def get_fan_speed(self, fan: FansEnum) -> int | None:
        if fan == FansEnum.PART_COOLING:
            if self._cooling_fan_speed_override_time is not None:
                return self._cooling_fan_speed_override
            else:
                return self._cooling_fan_speed_percentage
        elif fan == FansEnum.AUXILIARY:
            if self._aux_fan_speed_override_time is not None:
                return self._aux_fan_speed_override
            else:
                return self._aux_fan_speed_percentage
        elif fan == FansEnum.CHAMBER:
            if self._chamber_fan_speed_override_time is not None:
                return self._chamber_fan_speed_override
            else:
                return self._chamber_fan_speed_percentage
        elif fan == FansEnum.HEATBREAK:
            return self._heatbreak_fan_speed_percentage
        elif fan == FansEnum.SECONDARY_AUXILIARY:
            if self._secondary_aux_fan_speed_override_time is not None:
                return self._secondary_aux_fan_speed_override
            return self._secondary_aux_fan_speed_percentage
        elif fan == FansEnum.AMS3H_CHAMBER:
            return self._ams3h_chamber_fan_speed_percentage


class FirmwareUpdateError(Exception):
    """Raised when a firmware update can't be started."""


@dataclass
class Upgrade:
    """Upgrade class"""

    printer_name: str
    upgrade_progress: int
    new_version_state: int
    new_ver_list: list
    cur_version: str
    new_version: str

    def __init__(self, client):
        self._client = client
        self.printer_name = None
        self.upgrade_progress = 0
        self.new_version_state = 0
        self.new_ver_list = []
        self.cur_version = None
        self.new_version = None

    def release_url(self) -> str:
        """Return the release url"""
        device_mapping = {
            Printers.P1P: "p1",
            Printers.P1S: "p1",
            Printers.A1MINI: "a1-mini",
            Printers.A1: "a1",
            Printers.A2L: "a2",
            Printers.X1C: "x1",
            Printers.X1E: "x1e",
            Printers.X2D: "x2",
        }
        self.printer_name = device_mapping.get(self._client._device.info.device_type)
        if self.printer_name is None:
            return None
        return f"https://bambulab.com/en/support/firmware-download/{self.printer_name}"

    def install(self):
        """Install the update. Raises FirmwareUpdateError if it can't be started."""
        if self.printer_name is None:
            # printer_name is resolved by release_url(), which may not have run yet.
            self.release_url()
        if self.printer_name is None:
            raise FirmwareUpdateError(
                f"No firmware download page is known for printer model {self._client._device.info.device_type}"
            )

        url = get_upgrade_url(self.printer_name)
        if url is None:
            raise FirmwareUpdateError(
                "Could not retrieve the firmware download URL from bambulab.com"
            )

        template = upgrade_template(url)
        if template is None:
            raise FirmwareUpdateError(
                f"Could not parse the firmware download URL: {url}"
            )

        LOGGER.debug(template)
        self._client.publish(template)
        self._client.callback("event_printer_data_update")

    def print_update(self, data) -> bool:
        """Update the upgrade state"""
        old_data = f"{self.__dict__}"

        # Example payload for P1 printer
        # "upgrade_state": {
        #   "sequence_id": 0,
        #   "progress": "100",
        #   "status": "UPGRADE_SUCCESS",
        #   "consistency_request": false,
        #   "dis_state": 1,
        #   "err_code": 0,
        #   "force_upgrade": false,
        #   "message": "0%, 0B/s",
        #   "module": "ota",
        #   "new_version_state": 1,
        #   "cur_state_code": 0,
        #   "new_ver_list": [
        #     {
        #       "name": "ota",
        #       "cur_ver": "01.06.01.02",
        #       "new_ver": "01.07.00.00",
        #       "cur_release_type": 3,
        #       "new_release_type": 3
        #     }
        #   ]
        # },
        #
        # Example payload for P1 printer with outstanding AMS firmware update:
        # "upgrade_state": {
        #   "sequence_id": 0,
        #   "progress": "100",
        #   "status": "UPGRADE_SUCCESS",
        #   "consistency_request": false,
        #   "dis_state": 1,
        #   "err_code": 0,
        #   "force_upgrade": false,
        #   "message": "0%, 0B/s",
        #   "module": "ota",
        #   "new_version_state": 1,
        #   "cur_state_code": 0,
        #   "idx2": 2118490042,
        #   "new_ver_list": [
        #     {
        #       "name": "ams/0",
        #       "cur_ver": "00.00.06.44",
        #       "new_ver": "00.00.06.49",
        #       "cur_release_type": 0,
        #       "new_release_type": 1
        #      }
        #   ]
        # },
        #
        # Example payload for X1 printer
        # "upgrade_state": {
        #   "ahb_new_version_number": "",
        #   "ams_new_version_number": "",
        #   "consistency_request": false,
        #   "dis_state": 3,
        #   "err_code": 0,
        #   "ext_new_version_number": "",
        #   "force_upgrade": false,
        #   "idx": 4,
        #   "idx1": 3,
        #   "message": "RK1126 start write flash success",
        #   "module": "",
        #   "new_version_state": 1,
        #   "ota_new_version_number": "01.08.02.00",
        #   "progress": "100",
        #   "sequence_id": 0,
        #   "sn": "**REDACTED**",
        #   "status": "UPGRADE_SUCCESS"
        # },

        # Cross-validation on the remaining series is required.
        # Data values ​​for the upgrade_state dictionary
        state = data.get("upgrade_state", None)
        if state is not None:
            try:
                self.upgrade_progress = int(
                    state.get("progress", self.upgrade_progress)
                )
            except ValueError:
                # Prevents unexpected "" strings from being empty.
                self.upgrade_progress = 0
            if state.get("status") in ("UPGRADE_SUCCESS", "UPGRADE_FAIL"):
                # The upgrade has finished, so don't leave a stale progress
                # value behind or the update entity reports it as in progress.
                self.upgrade_progress = 0
            self.new_version_state = state.get(
                "new_version_state", self.new_version_state
            )
            self.cur_version = self._client._device.info.sw_ver
            self.new_version = self._client._device.info.sw_ver
            self.new_ver_list = state.get("new_ver_list", self.new_ver_list)
            if self.new_version_state == 1:
                if len(self.new_ver_list) > 0:
                    ota_info = next(
                        filter(lambda x: x["name"] == "ota", self.new_ver_list), {}
                    )
                    if ota_info:
                        self.cur_version = ota_info["cur_ver"]
                        self.new_version = ota_info["new_ver"]
                    if (
                        self.upgrade_progress == 100
                        and state.get("message") == "0%, 0B/s"
                    ):
                        self.upgrade_progress = 0
                elif state.get("ota_new_version_number", None) is not None:
                    self.new_version = state.get("ota_new_version_number")
                    if (
                        self.upgrade_progress == 100
                        and state.get("message") == "RK1126 start write flash success"
                    ):
                        self.upgrade_progress = 0
                elif "new_version_state" in state:
                    # Incremental progress reports need not repeat version metadata.
                    LOGGER.error(f"Unable to interpret {state}")

        return old_data != f"{self.__dict__}"


# Filament sources are identified two different ways and the numbering is not the same.
#
# A flat *slot* index is what print.ams_mapping and the cloud amsDetailMapping 'ams' field use.
# The four regular AMS units reserve slots 0-15 as 'unit * 4 + tray', and AMS HT units follow
# on from there at 16-23, one slot each. Observed in an amsDetailMapping entry pairing
# {'ams': 16} with {'amsId': 128, 'slotId': 0}.
#
# A *unit* id is what the module names (n3s/128), amsDetailMapping 'amsId' and the active tray
# report. Regular units are 0-3 and AMS HT units are 128-135.
AMS_TRAYS_PER_UNIT = 4
AMS_UNIT_COUNT = 4
AMS_SLOT_COUNT = AMS_UNIT_COUNT * AMS_TRAYS_PER_UNIT
AMS_HT_COUNT = 8
AMS_HT_SLOT_BASE = AMS_SLOT_COUNT
AMS_HT_SLOT_END = AMS_HT_SLOT_BASE + AMS_HT_COUNT
AMS_HT_UNIT_BASE = 128
AMS_HT_UNIT_END = AMS_HT_UNIT_BASE + AMS_HT_COUNT
# The AMS built into a Swaptek printer has a flat slot range of its own, chosen by its model and
# not its unit id (Bambu Studio's DevAms::GetTrayId). Observed on a P3C: AMS 3P unit 33 tray 3
# is print.mapping 0x2103 and amsMapping / amsDetailMapping 'ams' 40.
RACK_AMS_SLOT_BASE = {
    "AMS 3H": 28,
    "AMS 3P": 37,
}
# The AMS Lite of an A2L is unit 16, not 0, and has the flat slots between the AMS HT units and
# the rack units. Observed on an A2L: unit 16 tray 2 is print.mapping 0x1002 and ams_mapping /
# amsMapping / amsDetailMapping 'ams' 26, the latter paired with {'amsId': 16, 'slotId': 2}.
AMS_LITE_MIXED_UNIT = 16
AMS_LITE_MIXED_SLOT_BASE = AMS_HT_SLOT_END
AMS_LITE_MIXED_SLOT_END = AMS_LITE_MIXED_SLOT_BASE + AMS_TRAYS_PER_UNIT


def rack_ams_slot(index: int) -> tuple[str, int] | None:
    """The rack AMS model and tray for a flat slot index, or None if it isn't a rack AMS slot."""
    for model, base in RACK_AMS_SLOT_BASE.items():
        if base <= index < base + RACK_AMS_SLOT_COUNT[model]:
            return model, index - base
    return None


# Characters that cannot appear in a file name on the printer's storage. The printer stores
# each one in a model name as its hex code with the '%' dropped: a project called
# "Hase / Osterhase" is saved as "Hase 2f Osterhase.gcode.3mf". The MQTT payload still
# carries the original name, so the two have to be reconciled before they can be compared.
FILENAME_ILLEGAL_CHARS = '/\\:*?"<>|'


def encode_illegal_filename_chars(name: str) -> str:
    """The spelling the printer uses on disk for a model name: illegal characters as lowercase hex."""
    return "".join(
        format(ord(c), "02x") if c in FILENAME_ILLEGAL_CHARS else c for c in name
    )


def has_illegal_filename_chars(name: str) -> bool:
    return any(c in FILENAME_ILLEGAL_CHARS for c in name)


# Characters that commonly differ between a task name and the file it was saved as: a file copied
# by hand often has underscores where the title has spaces.
FILENAME_SEPARATOR_CHARS = " _-"


_MODEL_TITLE_RE = re.compile(r'<metadata name="Title">([^<]*)</metadata>')


def model_title(path: str) -> str:
    """The Title a 3mf was saved with. A print started from the printer's own file list reports
    this as its task name, and it need not match the file name."""
    with ZipFile(path) as archive:
        with archive.open("3D/3dmodel.model") as model:
            head = model.read(65536).decode("utf-8", errors="ignore")
    match = _MODEL_TITLE_RE.search(head)
    return html.unescape(match.group(1)).strip() if match else ""


def model_gcode_checksums(path: str, plate: str) -> frozenset[tuple[str, int]]:
    """Name and checksum of the plate's gcode in a 3mf, or of every plate's when plate is empty.
    Empty when the 3mf doesn't hold that gcode. Two files with the same result print the same."""
    name = rf"Metadata/plate_{re.escape(plate) if plate else '[0-9]+'}\.gcode"
    with ZipFile(path) as archive:
        return frozenset(
            (entry.filename, entry.CRC)
            for entry in archive.infolist()
            if re.fullmatch(name, entry.filename)
        )


def task_name_variants(name: str) -> list[str]:
    """The task name as reported, plus the same with XML character references decoded. The firmware
    copies a 3mf title into the MQTT task name verbatim, so a title containing & < > or quotes
    arrives as &amp; &lt; &gt; &quot; while the file on disk carries the real characters."""
    variants = [name]
    decoded = html.unescape(name)
    if decoded != name:
        variants.append(decoded)
    return variants


# Substitutions observed for a character that cannot appear in a file name: the printer's hex
# code ("/" -> "2f"), an underscore, or nothing at all (Bambu Studio deletes it when saving to
# the card). Anything broader lets an illegal character stand for unrelated text, which turns a
# missed match into a wrong one.
ILLEGAL_CHAR_SUBSTITUTION = "(?:[0-9a-f]{2}|_)?"


def model_name_pattern(name: str) -> re.Pattern:
    """A pattern matching any on-disk spelling of a model name.

    A run of spaces, underscores, hyphens and illegal characters is treated as one gap: Bambu
    Studio deletes the illegal characters and collapses the whitespace around them, so
    "Mini Hase / Osterhase" is saved as "Mini_Hase_Osterhase". Within a gap each illegal
    character may appear as one of the observed substitutions. Case is ignored.
    """
    separator = f"[{re.escape(FILENAME_SEPARATOR_CHARS)}]"
    gap_chars = FILENAME_SEPARATOR_CHARS + FILENAME_ILLEGAL_CHARS
    parts = []
    i = 0
    while i < len(name):
        if name[i] not in gap_chars:
            parts.append(re.escape(name[i]))
            i += 1
            continue
        end = i
        while end < len(name) and name[end] in gap_chars:
            end += 1
        illegal_count = sum(1 for c in name[i:end] if c in FILENAME_ILLEGAL_CHARS)
        if illegal_count:
            parts.append(
                f"{separator}*".join(
                    [""] + [ILLEGAL_CHAR_SUBSTITUTION] * illegal_count + [""]
                )
            )
        elif i == 0 or end == len(name):
            parts.append(f"{separator}*")
        else:
            parts.append(f"{separator}+")
        i = end
    return re.compile("".join(parts), re.IGNORECASE)


def is_same_reported_name(title: str, reported_name: str) -> bool:
    """Whether a printer's reported name is this title. P1 and A1 printers report "/" as "_"."""

    def normalize(name: str) -> str:
        return "".join("_" if c in FILENAME_ILLEGAL_CHARS else c for c in name).strip()

    return normalize(title) == normalize(reported_name)


def strip_model_extension(filename: str) -> str:
    lowered = filename.lower()
    for extension in (".gcode.3mf", ".3mf"):
        if lowered.endswith(extension):
            return filename[: -len(extension)]
    return filename


def ams_slot_name(index: int) -> str | None:
    """Human readable name for an AMS slot index, or None if the index isn't a real slot."""
    if 0 <= index < AMS_SLOT_COUNT:
        return f"AMS {(index // AMS_TRAYS_PER_UNIT) + 1} Tray {(index % AMS_TRAYS_PER_UNIT) + 1}"

    # An AMS HT holds a single spool so there is no tray number to disambiguate. Accept the unit
    # id as well as the slot index since both numbering schemes appear in the payloads.
    if AMS_HT_SLOT_BASE <= index < AMS_HT_SLOT_END:
        return f"AMS HT {index - AMS_HT_SLOT_BASE + 1}"
    if AMS_HT_UNIT_BASE <= index < AMS_HT_UNIT_END:
        return f"AMS HT {index - AMS_HT_UNIT_BASE + 1}"

    if AMS_LITE_MIXED_SLOT_BASE <= index < AMS_LITE_MIXED_SLOT_END:
        return f"AMS Lite Tray {index - AMS_LITE_MIXED_SLOT_BASE + 1}"

    rack = rack_ams_slot(index)
    if rack is not None:
        model, tray = rack
        return f"{model} Tray {tray + 1}"

    return None


def normalize_ams_slot(index: int) -> int:
    """A touchscreen-started print reports an AMS HT slot as 'unit * 4 + tray' (unit 129 -> 516).
    Map that to the flat slot index used everywhere else (16 + unit - 128)."""
    unit, tray = divmod(index, AMS_TRAYS_PER_UNIT)
    if tray == 0 and AMS_HT_UNIT_BASE <= unit < AMS_HT_UNIT_END:
        return AMS_HT_SLOT_BASE + unit - AMS_HT_UNIT_BASE
    return index


def ams_slot_location(
    index: int, rack_units: dict[str, int] | None = None
) -> dict | None:
    """AMS unit id and tray for a flat slot index, or None if the index isn't a real slot.

    rack_units maps a rack AMS model to its unit id on this printer.
    """
    if 0 <= index < AMS_SLOT_COUNT:
        return {"ams": index // AMS_TRAYS_PER_UNIT, "tray": index % AMS_TRAYS_PER_UNIT}
    if AMS_HT_SLOT_BASE <= index < AMS_HT_SLOT_END:
        return {"ams": AMS_HT_UNIT_BASE + index - AMS_HT_SLOT_BASE, "tray": 0}
    if AMS_LITE_MIXED_SLOT_BASE <= index < AMS_LITE_MIXED_SLOT_END:
        return {
            "ams": AMS_LITE_MIXED_UNIT,
            "tray": index - AMS_LITE_MIXED_SLOT_BASE,
        }
    rack = rack_ams_slot(index)
    if rack is not None and rack[0] in (rack_units or {}):
        return {"ams": rack_units[rack[0]], "tray": rack[1]}
    return None


def tray_mapping_location(value: int) -> dict | None:
    """AMS unit id and tray for a print.mapping entry, encoded like extruder 'snow' (unit << 8 | tray)."""
    # 0xFFFF is a project filament the plate doesn't use. Units 254/255 are the external spools.
    if value == 0xFFFF:
        return None
    return {"ams": value >> 8, "tray": value & 0xFF}


def tray_mapping_slot_index(
    value: int, rack_models: dict[int, str] | None = None
) -> int | None:
    """Flat AMS slot index for a print.mapping entry, or None for external spools and unused filaments.

    rack_models maps the unit id of a rack AMS on this printer to its model.
    """
    unit, tray = value >> 8, value & 0xFF
    if 0 <= unit < AMS_UNIT_COUNT and 0 <= tray < AMS_TRAYS_PER_UNIT:
        return unit * AMS_TRAYS_PER_UNIT + tray
    if AMS_HT_UNIT_BASE <= unit < AMS_HT_UNIT_END and tray == 0:
        return AMS_HT_SLOT_BASE + unit - AMS_HT_UNIT_BASE
    if unit == AMS_LITE_MIXED_UNIT and 0 <= tray < AMS_TRAYS_PER_UNIT:
        return AMS_LITE_MIXED_SLOT_BASE + tray
    model = (rack_models or {}).get(unit)
    if model in RACK_AMS_SLOT_BASE and 0 <= tray < RACK_AMS_SLOT_COUNT[model]:
        return RACK_AMS_SLOT_BASE[model] + tray
    return None


# File in the integration's cache that remembers the last ams_mapping seen at a print start, so it
# can be restored if Home Assistant restarts mid-print. Older firmware only sends it at that moment.
ACTIVE_PRINT_RECORD = "active_print_job.json"
# The fields that must match for a saved ams_mapping to belong to the print that is running.
ACTIVE_PRINT_IDENTITY = ("subtask_name", "task_id", "plate_idx", "gcode_start_time")
# An ams_mapping that arrives while idle belongs to a print about to start. If none has started
# after this many seconds, the print was rejected or canceled and the mapping is dropped.
AMS_MAPPING_MAX_AGE = 600


# Cloud task statuses of a job that has ended, successfully or not.
CLOUD_TASK_ENDED_STATUSES = (2, 3)
# Seconds to wait before each new attempt to get a running cloud print's own task. When the print
# starts, the cloud can still list the previous job as the newest or have no weight for this one.
CLOUD_TASK_RETRY_DELAYS = (15, 30, 60, 120, 300, 600)


# Files kept in the local print history and timelapse caches. A sidecar shares its primary
# file's base name and is removed along with it.
PRINT_CACHE_EXTENSIONS = [".3mf"]
PRINT_CACHE_SIDECAR_EXTENSIONS = [".jpg", ".jpeg", ".png", ".slice_info.config"]
TIMELAPSE_CACHE_EXTENSIONS = [".mp4", ".avi", ".mov"]
TIMELAPSE_CACHE_SIDECAR_EXTENSIONS = [".jpg", ".jpeg", ".png"]


@dataclass
class PrintJob:
    """Return all information related content"""

    print_percentage: int
    gcode_state: str
    file_type_icon: str
    gcode_file: str
    gcode_file_downloaded: str
    _subtask_name: str
    model_id: str
    task_id: str
    subtask_id: str
    plate_idx: int
    start_time: datetime
    end_time: datetime
    finish_time: datetime
    last_timelapse_path: str | None
    remaining_time: int
    current_layer: int
    total_layers: int
    print_error: int
    print_weight: float
    print_length: int
    print_bed_type: str
    _print_type: str
    _ams_print_weights: dict[int, float]
    _ams_print_lengths: dict[int, float]
    _skipped_objects: list
    _printable_objects: dict
    _gcode_file_prepare_percent: int
    _loaded_model_data: bool
    _ftpRunAgain: bool
    _ftpThread: threading.Thread
    _ftp_download_percentage: int

    def __init__(self, client):
        self._client = client
        self.print_percentage = 0
        self.gcode_state = "unknown"
        self.gcode_file = ""
        self.gcode_file_downloaded = ""
        self._subtask_name = ""
        self.model_id = ""
        self.task_id = ""
        self.subtask_id = ""
        self.plate_idx = 0
        self.start_time = None
        self.end_time = None
        self.finish_time = None
        # Local path of the most recently downloaded timelapse video, if any.
        self.last_timelapse_path = None
        self.remaining_time = 0
        self.current_layer = 0
        self.total_layers = 0
        self.print_error = 0
        self.print_weight = 0
        self.ams_mapping = []
        self._tray_mapping = None
        self._ams_print_weights = {}
        self._ams_print_lengths = {}
        self.print_length = 0
        self.print_bed_type = "unknown"
        self.file_type_icon = "mdi:file"
        self._print_type = ""
        self._printable_objects = {}
        self._skipped_objects = []
        self._gcode_file_prepare_percent = -1
        self._loaded_model_data = False
        self._ftpRunAgain = False
        self._ftpThread = None
        self._ftp_download_percentage = 100
        self._next_model_retry_at = 0.0
        # A print started from the printer's screen can start without a task name, and the
        # printer may never send it again unprompted. See _request_missing_task_name.
        self._task_name_requests = 0
        self._next_task_name_request_at = None
        # Set once every media source has failed to list files, so the warning isn't repeated each print.
        self._media_unreachable_warned = False
        # Set once the hint to sign in to Bambu Cloud has been logged, so it isn't repeated each print.
        self._cloud_task_hint_logged = False
        # The same for the hint that a local print has no cloud task to fall back on.
        self._no_cloud_task_hint_logged = False
        self._task_data = None
        self._cloud_task_retries = 0
        # None until the cloud has been asked about the print that is running.
        self._next_cloud_task_retry_at = None
        # The print figures were read from the printer, so a cloud retry must not replace them.
        self._model_metadata_loaded = False
        self._gcode_start_time = ""
        # An ams_mapping arrived that hasn't been written to the restart record yet.
        self._ams_mapping_unsaved = False
        self._ams_mapping_received_at = 0.0
        # Startup restore is retried once the print's name arrives.
        self._restore_pending = False
        self._active_print_record_deleted = False
        # The restart record written for the print that is running, None once the printer is idle.
        self._active_print_record = None

    @property
    def elapsed_time(self) -> int | None:
        """Whole minutes the current or most recent print has been running.

        Counts up while printing and is frozen once the print finishes, fails or is
        canceled, matching the "print elapsed time" shown on the printer screen.
        """
        if self.start_time is None:
            return None
        end = self.finish_time
        if end is None:
            if self.gcode_state in ("IDLE", "FAILED", "FINISH"):
                # e.g. after a restart: only the cloud task's end time is available.
                end = self.end_time
            else:
                end = get_end_time(0)
        if end is None:
            return None
        return max(0, int((end - self.start_time).total_seconds() // 60))

    @property
    def last_timelapse_name(self) -> str | None:
        """File name of the most recently downloaded timelapse video."""
        if not self.last_timelapse_path:
            return None
        return os.path.basename(self.last_timelapse_path)

    @property
    def model_download_percentage(self) -> int:
        return self._ftp_download_percentage

    def _end_failed_model_download(self) -> None:
        # A download that fails part way must not leave the percentage below 100: the cards
        # treat anything under 100 as a download in progress and show it over the cover image.
        if self._ftp_download_percentage != 100:
            self._ftp_download_percentage = 100
            self._client.callback("event_printer_data_update")

    @property
    def get_printable_objects(self) -> json:
        return self._printable_objects

    @property
    def get_skipped_objects(self) -> str:
        return self._skipped_objects

    @property
    def get_ams_mapping(self) -> list:
        """AMS unit and tray per slicer filament, None for filaments without a known slot."""
        # print.mapping is part of the full status on newer firmware. Older printers only send
        # ams_mapping, once at the start of a print.
        if self._tray_mapping is not None:
            return [tray_mapping_location(value) for value in self._tray_mapping]
        rack_units = {model: unit for unit, model in self._rack_ams_models().items()}
        return [
            ams_slot_location(index, rack_units) for index in self.ams_mapping or []
        ]

    def _rack_ams_models(self) -> dict[int, str]:
        """Unit id to model for the AMS built into this printer, if it has one."""
        models = {}
        # A copy: this runs on the model download thread while MQTT can add a unit.
        for unit, ams in list(self._client._device.ams.data.items()):
            # The model reported in the unit's status comes before its version module.
            for model in (ams.model, ams.reported_model):
                if model in RACK_AMS_SLOT_BASE:
                    models[unit] = model
                    break
        return models

    def _filament_slot_indexes(self) -> list:
        """Flat AMS slot index per slicer filament, None where the filament isn't on an AMS slot.

        ams_mapping is only sent when a print starts. Newer firmware also reports print.mapping in
        every full status, so it still gives the trays when the integration restarted mid-print.
        """
        if self.ams_mapping:
            return list(self.ams_mapping)
        rack_models = self._rack_ams_models()
        return [
            tray_mapping_slot_index(value, rack_models)
            for value in self._tray_mapping or []
        ]

    @property
    def get_print_weights(self) -> dict:
        values = {}
        if self._client._device.external_spool[0].active:
            values["External Spool"] = self.print_weight
        elif self._client._device.external_spool[1].active:
            values["External Spool 2"] = self.print_weight
        else:
            for index, weight in sorted(self._ams_print_weights.items()):
                name = ams_slot_name(index)
                if weight != 0 and name is not None:
                    values[name] = weight
        return values

    @property
    def get_print_lengths(self) -> dict:
        values = {}
        if self._client._device.external_spool[0].active:
            values["External Spool"] = self.print_length
        elif self._client._device.external_spool[1].active:
            values["External Spool 2"] = self.print_length
        else:
            for index, length in sorted(self._ams_print_lengths.items()):
                name = ams_slot_name(index)
                if length != 0 and name is not None:
                    values[name] = length
        return values

    @property
    def subtask_name(self) -> str:
        return None if self._subtask_name == "" else self._subtask_name

    @property
    def task_name(self) -> str | None:
        """The name of the print to show to the user.

        For a MakerWorld print the printer reports the print profile's title as the subtask name. The
        job's cloud task has the model's name too. Use subtask_name to find the print's files.
        """
        # Read once, a new print clears it on another thread.
        task = self._task_data
        if (
            self._subtask_name != ""
            and task is not None
            and self._is_own_cloud_task(task)
        ):
            model_title = task.get("designTitle")
            profile_title = task.get("instanceTitle")
            # A name the user gave the print is not the profile title and is kept.
            if (
                model_title
                and profile_title
                and is_same_reported_name(profile_title, self._subtask_name)
            ):
                return model_title
        return self.subtask_name

    @property
    def print_type(self) -> str:
        return "unknown" if self._print_type == "" else self._print_type

    def print_update(self, data) -> bool:
        old_data = f"{self.__dict__}"

        # Example payload:
        # {
        #     "print": {
        #         "gcode_start_time": "1681479206",
        #         "gcode_state": "IDLE",
        #         "mc_print_stage": "1",
        #         "mc_percent": 100,
        #         "mc_remaining_time": 0,
        #         "wifi_signal": "-53dBm",
        #         "print_type": "idle",
        #         "ipcam": {
        #             "ipcam_dev": "1",
        #             "ipcam_record": "enable"
        #             "resolution": "1080p",        # X1 only
        #             "timelapse": "disable"
        #         },
        #         "layer_num": 0,
        #         "total_layer_num": 0,

        self.print_percentage = data.get("mc_percent", self.print_percentage)
        previous_gcode_state = self.gcode_state
        self.gcode_state = data.get("gcode_state", self.gcode_state)
        if self.gcode_state.lower() not in GCODE_STATE_OPTIONS:
            if self.gcode_state != "":
                LOGGER.error(
                    f"Unknown gcode_state. Please log an issue : '{self.gcode_state}'"
                )
            self.gcode_state = "unknown"
        if previous_gcode_state != self.gcode_state:
            LOGGER.debug(f"GCODE_STATE: {previous_gcode_state} -> {self.gcode_state}")
        if self.gcode_state in ("PREPARE", "SLICING"):
            # The printer keeps reporting the previous print's mc_percent until the new one is running.
            self.print_percentage = 0
        old_gcode_file = self.gcode_file
        self.gcode_file = data.get("gcode_file", self.gcode_file)
        if old_gcode_file != self.gcode_file:
            LOGGER.debug(f"GCODE_FILE: {self.gcode_file}")
        self._print_type = data.get("print_type", self._print_type)
        if self._print_type.lower() not in PRINT_TYPE_OPTIONS:
            if self._print_type != "":
                LOGGER.debug(
                    f"Unknown print_type. Please log an issue : '{self._print_type}'"
                )
            self._print_type = "unknown"
        old_subtask_name = self._subtask_name
        self._subtask_name = data.get("subtask_name", self._subtask_name)
        if old_subtask_name != self._subtask_name:
            LOGGER.debug(f"SUBTASK_NAME: {self._subtask_name}")

        self.model_id = data.get("model_id", self.model_id)
        self.task_id = data.get("task_id", self.task_id)
        self.subtask_id = data.get("subtask_id", self.subtask_id)
        self.plate_idx = data.get("plate_idx", self.plate_idx)

        # Printer-initiated prints and reprints can reach RUNNING before the
        # printer reports a subtask name. In that case model data is initially
        # loaded using the newest 3mf on the printer as a fallback, which may
        # belong to an older print. Resolve the model again once the real task
        # name arrives so the cover image and metadata match the active print.
        if (
            old_subtask_name == ""
            and self._subtask_name != ""
            and self._loaded_model_data
            and self.gcode_state not in ("IDLE", "FAILED", "FINISH", "unknown")
        ):
            LOGGER.debug("SUBTASK_NAME ARRIVED AFTER MODEL DATA; RELOADING MODEL")
            self._clear_model_data()
            self._update_task_data()
        self.file_type_icon = (
            "mdi:file" if self._print_type != "cloud" else "mdi:cloud-outline"
        )
        previous_layer = self.current_layer
        self.current_layer = data.get("layer_num", self.current_layer)
        self.total_layers = data.get("total_layer_num", self.total_layers)
        if "ams_mapping" in data:
            self.ams_mapping = [
                normalize_ams_slot(index) for index in data["ams_mapping"]
            ]
            self._ams_mapping_unsaved = len(self.ams_mapping) > 0
            self._ams_mapping_received_at = time.monotonic()
        self._tray_mapping = data.get("mapping", self._tray_mapping)
        self._skipped_objects = data.get("s_obj", self._skipped_objects)
        self._gcode_start_time = str(
            data.get("gcode_start_time", self._gcode_start_time)
        )

        # Initialize task data at startup. An idle printer that still reports its last job's
        # name shows that job, like Bambu Studio. An idle printer that reports no name has no
        # job to show: the lookup would only guess the newest 3mf on the printer, which can be
        # a print from long ago (issue #2445).
        if previous_gcode_state == "unknown" and self.gcode_state != "unknown":
            self._restore_active_print_record()
            if self.gcode_state != "IDLE" or self._subtask_name != "":
                self._update_task_data()
            self._download_timelapse()

        # Generate the end_time from the remaining_time mqtt payload value if present.
        if data.get("mc_remaining_time") is not None:
            existing_remaining_time = self.remaining_time
            self.remaining_time = data.get("mc_remaining_time")
            if existing_remaining_time != self.remaining_time:
                end_time = get_end_time(self.remaining_time)
                if end_time != self.end_time:
                    self.end_time = end_time
                    LOGGER.debug(f"END TIME2: {self.end_time}")

        # Handle print start
        previously_idle = (
            previous_gcode_state == "IDLE"
            or previous_gcode_state == "FAILED"
            or previous_gcode_state == "FINISH"
        )
        currently_idle = (
            self.gcode_state == "IDLE"
            or self.gcode_state == "FAILED"
            or self.gcode_state == "FINISH"
        )

        if previously_idle and not currently_idle:
            self._client.callback("event_print_started")

            # Sometimes the download completes so fast we go from a prior print's 100% to 100% for the new print in one update.
            # Make sure we catch that case too. And Lan Mode never sets this - make sure we init it to 0.
            self._gcode_file_prepare_percent = 0

            # Clear existing cover & pick image data before attempting any fresh download.
            self._clear_model_data()

            # Generate the start_time when printer moves from idle to another state. Original attempt with remaining time
            # becoming non-zero didn't work as it never bounced to zero in at least the scenario where a print was canceled.
            # We can use the existing get_end_time helper to format date.now() as desired by passing 0.
            self.start_time = get_end_time(0)
            # Make sure we don't keep using a stale end time.
            self.end_time = None
            self.finish_time = None
            LOGGER.debug(f"GENERATED START TIME: {self.start_time}")

            self._task_name_requests = 0
            self._next_task_name_request_at = (
                time.monotonic() + self.TASK_NAME_REQUEST_DELAY
            )

            if not self._client.model_download_enabled:
                # We can update task data from the cloud immediately. But ftp has to wait.
                self._update_task_data()

        # Handle layer change. The reset to 0 between prints isn't a layer, and the first data after
        # connecting mid-print only tells us the layer already in progress.
        if (
            previous_gcode_state != "unknown"
            and self.current_layer > 0
            and self.current_layer != previous_layer
        ):
            self._client.callback("event_print_layer_changed")

        old_gcode_file_prepare_percent = self._gcode_file_prepare_percent
        self._gcode_file_prepare_percent = int(
            data.get(
                "gcode_file_prepare_percent", str(self._gcode_file_prepare_percent)
            )
        )
        if self.gcode_state == "PREPARE":
            LOGGER.debug(
                f"DOWNLOAD PERCENTAGE: {old_gcode_file_prepare_percent} -> {self._gcode_file_prepare_percent}"
            )

        # If we are FTP enabled and we haven't yet downloaded the model data, see if we can now.
        if not self._loaded_model_data:
            if self._client._device.supports_feature(
                Features.SUPPORTS_EARLY_FTP_DOWNLOAD
            ):
                if (
                    self.gcode_state == "PREPARE"
                    and old_gcode_file_prepare_percent > 0
                    and old_gcode_file_prepare_percent
                    != self._gcode_file_prepare_percent
                    and self._gcode_file_prepare_percent >= 99
                ):
                    # P1 sometimes only gets to 99% download and never reaches 100% so we treat 99% as complete.

                    # Now we can update the model data by ftp. By this point the model has been successfully loaded to the printer.
                    # and it's network stack is idle and shouldn't timeout or fail on us randomly.
                    LOGGER.debug("DOWNLOAD TO PRINTER IS COMPLETE")
                    self._update_task_data()

            if self.gcode_state == "RUNNING" and (
                previously_idle or previous_gcode_state == "PREPARE"
            ):
                # We haven't yet downloaded model data off the printer. Scenarios where this happens:
                # 1. This is a lan mode print where the gcode was pushed to the printer before the print ever started
                # 2. On the P1/P2/A1 download completes or prepare_percent never reaches 100
                # 3. Home Assistant restarted mid-print or upon print completion without previous state
                LOGGER.debug(f"REACHED {self.gcode_state} WITHOUT DOWNLOADING MODEL")
                self._update_task_data()

            # The printer can refuse media transfers for the entire initial
            # X1 retry window. Try again later while the same job is running.
            elif (
                self.gcode_state == "RUNNING"
                and time.monotonic() >= self._next_model_retry_at
            ):
                LOGGER.debug("RETRYING MISSING ACTIVE PRINT MEDIA")
                self._update_task_data()

        if self._cloud_task_retry_due():
            self._retry_cloud_task()

        self._request_missing_task_name()

        print_ended = (
            currently_idle and not previously_idle and previous_gcode_state != "unknown"
        )
        if print_ended:
            # Record before firing the finished/failed events so automations see the final elapsed time.
            self.finish_time = get_end_time(0)

        # When a print is canceled by the user, this is the payload that's sent. A couple of seconds later
        # print_error will be reset to zero.
        # {
        #     "print": {
        #         "print_error": 50348044,
        #     }
        # }
        timelapseDownloaded = False
        isCanceledPrint = False
        if data.get("print_error") == 50348044 and self.print_error == 0:
            isCanceledPrint = True
            self._download_timelapse()
            timelapseDownloaded = True
            self._client.callback("event_print_canceled")
        self.print_error = data.get("print_error", self.print_error)

        # Handle print failed
        if (
            previous_gcode_state != "unknown"
            and previous_gcode_state != "FAILED"
            and self.gcode_state == "FAILED"
        ):
            if not isCanceledPrint:
                self._client.callback("event_print_failed")
                if not timelapseDownloaded:
                    self._download_timelapse()
                    timelapseDownloaded = True

        # Handle print paused (by the user, a filament runout or a printer error)
        if previous_gcode_state == "RUNNING" and self.gcode_state == "PAUSE":
            self._client.callback("event_print_paused")

        # Handle print finish
        if (
            previous_gcode_state != "unknown"
            and previous_gcode_state != "FINISH"
            and self.gcode_state == "FINISH"
        ):
            if not timelapseDownloaded:
                self._download_timelapse()
                timelapseDownloaded = True
            self._client.callback("event_print_finished")

        if print_ended:
            if self.start_time is not None:
                # self.end_time isn't updated if we hit an AMS retract at print end but the printer does count that entire
                # paused time as usage hours. So we need to use the current time instead of the last recorded end time in
                # our calculation here.
                duration = self.finish_time - self.start_time
                # Round usage hours to 2 decimal places (about 1/2 a minute accuracy)
                new_hours = round((duration.total_seconds() / 60 / 60) * 100) / 100
                LOGGER.debug(f"NEW USAGE HOURS: {new_hours}")
                self._client._device.info.usage_hours += new_hours

        self._update_active_print_record()

        return old_data != f"{self.__dict__}"

    # Pushall is heavy on the P1 series, so ask sparingly: once shortly after the print starts,
    # then at most twice more, five minutes apart.
    TASK_NAME_REQUEST_DELAY = 30
    TASK_NAME_REQUEST_INTERVAL = 300
    TASK_NAME_REQUEST_LIMIT = 3

    def _request_missing_task_name(self) -> None:
        """Ask the printer for its full status while a print it started has no task name.

        A reprint started from the printer's screen reports an empty subtask_name when it
        starts. Some printers send the name a couple of minutes later; an X1C was seen to
        send it only in reply to a pushall, three hours into the print. Until the name
        arrives the model data comes from a guess and can belong to an older print. Once it
        arrives, print_update reloads the model data for the named print.
        """
        if (
            self._subtask_name != ""
            or not self._is_printing()
            or self._next_task_name_request_at is None
            or self._task_name_requests >= self.TASK_NAME_REQUEST_LIMIT
        ):
            return
        now = time.monotonic()
        if now < self._next_task_name_request_at:
            return
        self._task_name_requests += 1
        self._next_task_name_request_at = now + self.TASK_NAME_REQUEST_INTERVAL
        LOGGER.debug(
            f"Task name still missing; requesting full status "
            f"({self._task_name_requests}/{self.TASK_NAME_REQUEST_LIMIT})"
        )
        from .commands import PUSH_ALL

        self._client.publish(PUSH_ALL)

    def _is_printing(self) -> bool:
        return self.gcode_state not in ("IDLE", "FAILED", "FINISH", "unknown")

    def _active_print_identity(self) -> dict:
        return {
            "subtask_name": self._subtask_name,
            "task_id": str(self.task_id),
            "plate_idx": str(self.plate_idx),
            "gcode_start_time": self._gcode_start_time,
        }

    def _active_print_record_path(self) -> Path:
        return Path(self._client.cache_path) / "prints" / ACTIVE_PRINT_RECORD

    def _update_active_print_record(self):
        """Keep the restart record in step with the print that is running.

        It is written once an ams_mapping and the print's name are both known, and rewritten if the
        print's identity fills in later. Once the printer goes idle the record is deleted: the next
        print needs an ams_mapping of its own, so a touchscreen reprint of the same file never
        inherits the previous run's.
        """
        try:
            if not self._is_printing():
                self._active_print_record = None
                if self.gcode_state != "unknown":
                    self._delete_active_print_record()
                if self._ams_mapping_unsaved and (
                    time.monotonic() - self._ams_mapping_received_at
                    > AMS_MAPPING_MAX_AGE
                ):
                    # The print this mapping was sent for never started.
                    self._ams_mapping_unsaved = False
                return
            if not self._subtask_name:
                return
            if self._restore_pending:
                # The first status after startup didn't identify the print yet.
                self._restore_active_print_record()
            self._save_active_print_record()
        except Exception as e:
            # Never let the restart record break MQTT processing.
            LOGGER.warning(f"Unable to update the active print record: {e}")

    def _delete_active_print_record(self):
        if self._active_print_record_deleted:
            return
        self._active_print_record_deleted = True
        try:
            self._active_print_record_path().unlink(missing_ok=True)
        except (OSError, TypeError) as e:
            LOGGER.debug(f"Unable to delete the active print record: {e}")

    def _save_active_print_record(self):

        identity = self._active_print_identity()
        if self._ams_mapping_unsaved:
            record = {**identity, "ams_mapping": list(self.ams_mapping)}
        elif self._active_print_record is not None and any(
            self._active_print_record.get(key) != value
            for key, value in identity.items()
        ):
            record = {**self._active_print_record, **identity}
        else:
            return
        record["start_time"] = self.start_time.isoformat() if self.start_time else None

        self._ams_mapping_unsaved = False
        self._active_print_record = record
        self._active_print_record_deleted = False
        try:
            path = self._active_print_record_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            temp_path = path.with_suffix(".tmp")
            temp_path.write_text(json.dumps(record), encoding="utf-8")
            os.replace(temp_path, path)
            LOGGER.debug(f"Saved active print record: {record}")
        except (OSError, TypeError) as e:
            LOGGER.warning(f"Unable to save the AMS mapping for the active print: {e}")

    def _restore_active_print_record(self):
        """After a restart mid-print, recover the ams_mapping and start time the printer only sent at the start."""
        self._restore_pending = False
        if not self._is_printing() or self.ams_mapping:
            return
        if not self._subtask_name:
            self._restore_pending = True
            return
        try:
            path = self._active_print_record_path()
            record = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, TypeError, ValueError) as e:
            LOGGER.warning(f"Ignoring unreadable active print record: {e}")
            return
        if not isinstance(record, dict) or not isinstance(
            record.get("ams_mapping"), list
        ):
            LOGGER.warning(f"Ignoring malformed active print record {path}")
            return

        identity = self._active_print_identity()
        for key in ACTIVE_PRINT_IDENTITY:
            saved, current = str(record.get(key) or ""), identity[key]
            if key == "gcode_start_time" and (
                saved in ("", "0") or current in ("", "0")
            ):
                # Not every printer reports it. It is only used to tell two runs of one file apart.
                continue
            if saved != current:
                LOGGER.debug(
                    f"Active print record is for another print ({key}: '{saved}' != '{current}')"
                )
                return

        try:
            self.ams_mapping = [int(index) for index in record["ams_mapping"]]
        except TypeError, ValueError:
            LOGGER.warning(
                f"Ignoring malformed ams_mapping in active print record {path}"
            )
            return
        if self.start_time is None and record.get("start_time"):
            try:
                self.start_time = datetime.fromisoformat(record["start_time"])
            except TypeError, ValueError:
                LOGGER.debug(
                    f"Ignoring invalid start_time in active print record: {record['start_time']}"
                )
        self._active_print_record = record
        LOGGER.info(
            f"Restored AMS mapping {self.ams_mapping} for '{self._subtask_name}' after restart"
        )

    # FTP implementation differences between P1 and X1 printers:
    # - X1 includes the path in the returned filenames for the NLST command
    # - P1 just returns the bare filename
    #
    # Known filepath configurations:
    #
    # X1 lan mode print
    #   Orca 2.2.0 'print' of 3mf file
    #     "gcode_file": "/data/Metadata/plate_1.gcode",
    #     "subtask_name": "Clamshell Parts Box",
    #     FILE: /Clamshell Parts Box.gcode.3mf
    #
    # P1 lan mode print:
    #   Bambu Studio 'print' of 3mf file
    #     "gcode_file": "36mm.gcode.3mf",
    #     "subtask_name": "36mm",
    #     FILE: /36mm.gcode.3mf
    #
    # X1C cloud print:
    #   Bambu Studio 'print' of unsaved workspace
    #     gcode_filename = data/metadata/plate_1.gcode (ramdisk - not accessible via ftp)
    #     subtask_name = FILENAME
    #     FILE: /cache/FILENAME.3mf
    #
    # P1 cloud print:
    #   Bambu Studio 'print' of unsaved workspace
    #     gcode_filename = Cube + Cube + Cube + Cube + Cube.3mf
    #     subtask_name = Cube + Cube + Cube + Cube + Cube
    #     FILE: /cache/Cube + Cube + Cube + Cube + Cube.3mf
    #
    # X1 cloud print:
    #   Makerworld print
    #     gcode_filename = /data/metadata/plate_3.gcode
    #     subtask_name = Lovers Valentine Day Shadowbox
    #     FILE: /cache/Lovers Valentine Day Shadowbox.3mf
    #
    # P1 cloud print:
    #   Makerworld print
    #     gcode_filename = Lovers Valentine Day Shadowbox.3mf
    #     subtask_name = Lovers Valentine Day Shadowbox
    #     FILE: /cache/Lovers Valentine Day Shadowbox.3mf
    #

    def _remote_media_sources(self) -> list[RemoteMediaSource]:
        if not self._client.ftp_enabled:
            return []

        try:
            self._client.probe_remote_media_sources()
        except Exception as e:
            LOGGER.debug(
                f"Remote media source probe failed during media trigger: {type(e)} Args: {e}"
            )

        sources: list[RemoteMediaSource] = []
        if self._client.tcp6000_media_supported is True:
            sources.append(Tcp6000MediaSource(self._client))
        sources.append(Ftps990MediaSource(self._client))
        return sources

    def _close_remote_media_sources(self, sources: list[RemoteMediaSource]) -> None:
        for source in sources:
            try:
                source.close()
            except Exception:
                pass

    def _collect_remote_files(
        self,
        sources: list[RemoteMediaSource],
        media_type: str,
        extensions: list[str],
        ftps_search_paths: list[str] | None = None,
    ) -> list[RemoteMediaFile]:
        files: list[RemoteMediaFile] = []
        errors: list[str] = []
        for source in sources:
            try:
                source_files = source.list_files(
                    media_type=media_type,
                    extensions=extensions,
                    search_paths=ftps_search_paths
                    if source.name == Ftps990MediaSource.name
                    else None,
                )
                LOGGER.debug(
                    f"{source.name} found {len(source_files)} {media_type} candidate(s)"
                )
                files.extend(source_files)
            except Exception as e:
                LOGGER.debug(
                    f"{source.name} failed listing {media_type}: {type(e)} Args: {e}"
                )
                errors.append(f"{source.name}: {type(e).__name__}: {e}")

        self._report_media_reachability(media_type, sources, errors)
        return sort_newest_first(dedupe_remote_files(files))

    def _report_media_reachability(
        self, media_type: str, sources: list[RemoteMediaSource], errors: list[str]
    ) -> None:
        """Warn once when no media source could be read, and say when one works again."""
        if not sources:
            return
        if len(errors) == len(sources):
            if not self._media_unreachable_warned:
                self._media_unreachable_warned = True
                LOGGER.warning(
                    f"Could not read the printer's storage to fetch {media_type} files "
                    f"({'; '.join(errors)}). Print models and timelapses will not be cached "
                    f"until Home Assistant can reach the printer on port 990 (FTPS)."
                )
        elif self._media_unreachable_warned:
            self._media_unreachable_warned = False
            LOGGER.info(
                "The printer's storage is reachable again for model and timelapse downloads."
            )

    def _download_remote_file_atomic(
        self,
        source: RemoteMediaSource,
        remote_file: RemoteMediaFile,
        final_path: Path,
        progress_callback: ProgressCallback | None = None,
    ) -> int:
        final_path.parent.mkdir(parents=True, exist_ok=True)
        part_path = Path(f"{final_path}.part")
        try:
            if part_path.exists():
                part_path.unlink()
        except Exception:
            pass

        try:
            downloaded_size = source.download_file(
                remote_file,
                part_path,
                progress_callback=progress_callback,
            )
            expected_size = int(remote_file.size or 0)
            if expected_size > 0 and downloaded_size != expected_size:
                raise RemoteMediaError(
                    f"Remote download size mismatch for {remote_file.path}: "
                    f"{downloaded_size} != {expected_size}"
                )
            os.replace(part_path, final_path)
            return downloaded_size
        except Exception:
            try:
                if part_path.exists():
                    part_path.unlink()
            except Exception:
                pass
            raise

    def _same_remote_media_file(
        self, left: RemoteMediaFile, right: RemoteMediaFile
    ) -> bool:
        if left.media_type != right.media_type:
            return False
        if canonical_storage(left.storage) != canonical_storage(right.storage):
            return False
        left_path = left.path.replace("\\", "/").strip("/").lower()
        right_path = right.path.replace("\\", "/").strip("/").lower()
        if left_path and right_path and left_path == right_path:
            return True
        if left.size > 0 and right.size > 0 and left.size != right.size:
            return False
        return left.basename.lower() == right.basename.lower()

    def _remote_file_aliases(
        self,
        remote_files: list[RemoteMediaFile],
        selected: RemoteMediaFile,
    ) -> list[RemoteMediaFile]:
        aliases = [
            file
            for file in remote_files
            if self._same_remote_media_file(file, selected)
        ]
        return sorted(
            aliases,
            key=lambda file: (source_priority(file.source), file.sort_time, file.size),
            reverse=True,
        )

    def _remote_file_is_stable(
        self,
        source: RemoteMediaSource,
        remote_file: RemoteMediaFile,
        media_type: str,
        extensions: list[str],
        ftps_search_paths: list[str] | None = None,
        wait_seconds: float = 1.0,
    ) -> bool:
        expected_size = int(remote_file.size or 0)
        if expected_size <= 0:
            return True

        time.sleep(wait_seconds)
        try:
            refreshed_files = source.list_files(
                media_type=media_type,
                extensions=extensions,
                search_paths=ftps_search_paths
                if source.name == Ftps990MediaSource.name
                else None,
            )
        except Exception as e:
            LOGGER.debug(
                f"Could not confirm remote file stability for {remote_file.path}: {type(e)} Args: {e}"
            )
            return True

        refreshed = next(
            (
                file
                for file in refreshed_files
                if self._same_remote_media_file(file, remote_file)
            ),
            None,
        )
        if refreshed is None:
            LOGGER.debug(f"Remote file disappeared before download: {remote_file.path}")
            return False
        if int(refreshed.size or 0) != expected_size:
            LOGGER.debug(
                f"Remote file is still changing: {remote_file.path} "
                f"{expected_size} -> {refreshed.size}"
            )
            return False
        return True

    def _model_filenames_to_try(self) -> list[str]:
        filenames_to_try = []

        # The 3mf the printer says it is printing identifies this job. A task name doesn't: an
        # older job with the same name can still be on the printer under a different file name.
        if self.gcode_file.endswith(".3mf"):
            filenames_to_try.append(self.gcode_file)

        if self._subtask_name != "":
            # The raw name is only worth trying when it could be a file name at all. One containing
            # a path separator never is, and its truncated basename could match an unrelated file.
            names = []
            for task_name in task_name_variants(self._subtask_name):
                if "/" not in task_name and "\\" not in task_name:
                    names.append(task_name)
                if has_illegal_filename_chars(task_name):
                    names.append(encode_illegal_filename_chars(task_name))
            names = list(dict.fromkeys(names))
            for name in names:
                if name.endswith(".3mf"):
                    filenames_to_try.append(name)
                else:
                    filenames_to_try.append(f"{name}.3mf")
                    filenames_to_try.append(f"{name}.gcode.3mf")

        if (
            (self.gcode_file != "")
            and not self.gcode_file.endswith(".3mf")
            and (self._subtask_name != self.gcode_file)
        ):
            filenames_to_try.append(f"{self.gcode_file}.3mf")
            filenames_to_try.append(f"{self.gcode_file}.gcode.3mf")

        return list(dict.fromkeys(filenames_to_try))

    def _remote_model_matches(
        self, remote_file: RemoteMediaFile, candidate: str
    ) -> bool:
        candidate = candidate.replace("\\", "/").lstrip("/")
        remote_path = remote_file.path.replace("\\", "/").lstrip("/")
        remote_name = remote_file.basename.replace("\\", "/")
        return remote_path == candidate or remote_name == candidate.rsplit("/", 1)[-1]

    def _rank_model_candidates(
        self, remote_files: list[RemoteMediaFile]
    ) -> list[RemoteMediaFile]:
        """Best candidate first. Newest wins so an older file in /cache can't beat the job that
        was just sent, but that can only be judged if every candidate has a timestamp."""
        all_dated = all(file.modified is not None for file in remote_files)

        def score(remote_file: RemoteMediaFile) -> tuple:
            in_cache, sort_time, gcode_3mf, source_rank = self._model_candidate_score(
                remote_file
            )
            if all_dated:
                return (sort_time, in_cache, gcode_3mf, source_rank)
            return (in_cache, sort_time, gcode_3mf, source_rank)

        return sorted(remote_files, key=score, reverse=True)

    def _model_candidate_score(
        self, remote_file: RemoteMediaFile
    ) -> tuple[int, datetime, int, int]:
        path = remote_file.path.replace("\\", "/").lower()
        name = remote_file.basename.lower()
        in_cache = 1 if "/cache/" in path or path.startswith("cache/") else 0
        gcode_3mf = 1 if name.endswith(".gcode.3mf") else 0
        if remote_file.source == Ftps990MediaSource.name:
            source_rank = 2
        elif remote_file.source == Tcp6000MediaSource.name:
            source_rank = 1
        else:
            source_rank = 0
        return (in_cache, remote_file.sort_time, gcode_3mf, source_rank)

    def _select_model_file(
        self,
        remote_files: list[RemoteMediaFile],
        filenames_to_try: list[str],
    ) -> RemoteMediaFile | None:
        selected_files = self._select_model_files(remote_files, filenames_to_try)
        return selected_files[0] if selected_files else None

    def _select_model_files(
        self,
        remote_files: list[RemoteMediaFile],
        filenames_to_try: list[str],
        allow_newest_fallback: bool = True,
    ) -> list[RemoteMediaFile]:
        remote_files = [file for file in remote_files if "Metadata" not in file.path]
        for filename in filenames_to_try:
            matches = [
                file
                for file in remote_files
                if self._remote_model_matches(file, filename)
            ]
            if matches:
                ranked = self._rank_model_candidates(matches)
                selected = ranked[0]
                LOGGER.debug(
                    f"Selected model candidate {selected.path} from {selected.source}/{selected.storage}"
                )
                # Aliases of the selected file first, then every other match as a
                # fallback. A copy on a different storage volume is not an alias
                # (_same_remote_media_file rejects it), but it is often the only
                # copy the printer will actually serve.
                aliases = self._remote_file_aliases(matches, selected)
                remaining = [
                    file
                    for file in ranked
                    if not self._same_remote_media_file(file, selected)
                ]
                return aliases + remaining

        if self._subtask_name != "":
            # No candidate spelling matched. Accept a file whose name matches the task name once
            # case, separators and the substitution of illegal characters are allowed to differ.
            pattern = model_name_pattern(html.unescape(self._subtask_name))
            matches = [
                file
                for file in remote_files
                if pattern.fullmatch(strip_model_extension(file.basename))
            ]
            if matches:
                selected = self._rank_model_candidates(matches)[0]
                LOGGER.debug(
                    f"Matched task name '{self._subtask_name}' to {selected.path} from "
                    f"{selected.source}/{selected.storage} by pattern"
                )
                aliases = self._remote_file_aliases(matches, selected)
                remaining = [
                    file
                    for file in sorted(
                        matches, key=self._model_candidate_score, reverse=True
                    )
                    if not self._same_remote_media_file(file, selected)
                ]
                return aliases + remaining

        if self._subtask_name == "":
            if not allow_newest_fallback:
                # The newest 3mf is only a guess and often belongs to an older print. When the
                # active print's own thumbnail is already loaded, keep it rather than guess.
                LOGGER.debug(
                    "Task name unknown and active cover already loaded; not guessing the newest 3mf."
                )
                return []
            LOGGER.debug("Falling back to newest remote 3mf file across media sources.")
            sorted_files = sort_newest_first(remote_files)
            if not sorted_files:
                return []
            return self._remote_file_aliases(remote_files, sorted_files[0])

        if remote_files:
            # Without the names there is no telling whether the job's file is missing or named differently.
            shown = [
                file.path
                for file in sort_newest_first(remote_files)[:MODEL_CANDIDATES_LOGGED]
            ]
            more = len(remote_files) - len(shown)
            LOGGER.debug(
                f"No model candidate matched task name '{self._subtask_name}' "
                f"(tried {filenames_to_try}). Newest files on the printer: {shown}"
                + (f" and {more} more" if more > 0 else "")
            )
        return []

    def _model_cache_paths(self, remote_file: RemoteMediaFile) -> tuple[Path, Path]:
        cache_root = Path(self._client.cache_path) / "prints"
        size = int(remote_file.size)
        filename = remote_file.basename

        if remote_file.source == Ftps990MediaSource.name:
            relative_path = Path(remote_file.path.lstrip("/"))
            subdir = relative_path.parent
        else:
            subdir = Path("cache")

        if size <= 0:
            cache_file_path = cache_root / subdir / filename
            cache_file_path_legacy = cache_file_path
        elif filename.startswith(f"{size}-"):
            cache_file_path = cache_root / subdir / filename
            cache_file_path_legacy = (
                cache_root / subdir / filename.removeprefix(f"{size}-")
            )
        else:
            cache_file_path = cache_root / subdir / f"{size}-{filename}"
            cache_file_path_legacy = cache_root / subdir / filename

        return cache_file_path, cache_file_path_legacy

    def _download_model_file_from_remote(
        self,
        source: RemoteMediaSource,
        remote_file: RemoteMediaFile,
        progress_callback=None,
        force_download: bool = False,
    ) -> str | None:
        cache_file_path, cache_file_path_legacy = self._model_cache_paths(remote_file)
        size = int(remote_file.size)
        cache_file_path.parent.mkdir(parents=True, exist_ok=True)

        if (
            not force_download
            and size > 0
            and cache_file_path.exists()
            and cache_file_path.stat().st_size == size
        ):
            LOGGER.debug(f"File already in cache: {cache_file_path}")
            os.utime(cache_file_path, None)
            return str(cache_file_path)

        if (
            not force_download
            and size > 0
            and cache_file_path_legacy.exists()
            and cache_file_path_legacy.stat().st_size == size
        ):
            LOGGER.debug(f"File already in legacy cache: {cache_file_path_legacy}")
            extensions = [
                ".3mf",
                ".gcode",
                ".png",
                ".slice_info.config",
            ]
            for extension in extensions:
                src = cache_file_path_legacy.with_suffix("").with_suffix(extension)
                dst = cache_file_path.with_suffix("").with_suffix(extension)
                if src.exists():
                    LOGGER.debug(f"Moving {src} -> {dst}")
                    try:
                        shutil.move(str(src), str(dst))
                    except Exception as e:
                        LOGGER.debug(f"Failed moving {src} -> {dst}: {e}")
            os.utime(cache_file_path, None)
            return str(cache_file_path)

        total_start_time = time.time()
        last_percentage = -1
        last_progress_time: float | None = None
        self._ftp_download_percentage = 0

        def download_progress_callback(percentage: int) -> None:
            nonlocal last_percentage, last_progress_time
            if last_percentage == percentage:
                return

            self._ftp_download_percentage = int(percentage)
            self._client.callback("event_printer_data_update")
            if progress_callback:
                progress_callback(percentage)

            current_time = time.monotonic()
            if (
                percentage < 100
                and last_progress_time is not None
                and current_time - last_progress_time < MODEL_DOWNLOAD_PROGRESS_INTERVAL
            ):
                return

            LOGGER.debug(f"Remote model download progress: {percentage:.0f}%")
            last_percentage = percentage
            last_progress_time = current_time

        try:
            downloaded_size = self._download_remote_file_atomic(
                source,
                remote_file,
                cache_file_path,
                progress_callback=download_progress_callback,
            )
            download_progress_callback(100)
            download_time = time.time() - total_start_time
            download_speed = downloaded_size / download_time if download_time > 0 else 0
            LOGGER.debug(
                f"Successfully downloaded '{remote_file.path}' from {remote_file.source}/"
                f"{remote_file.storage} to cache. Time: {download_time:.0f}s, "
                f"Speed: {download_speed / 1024:.0f} KB/s"
            )
            return str(cache_file_path)
        except Exception as e:
            LOGGER.debug(
                f"Failed downloading model {remote_file.path} from {remote_file.source}/"
                f"{remote_file.storage}: {type(e)} Args: {e}"
            )
            self._end_failed_model_download()
            return None

    def _cached_model_file(self, remote_file: RemoteMediaFile) -> str | None:
        """The local copy of a printer 3mf, if the print cache already holds it. Never downloads."""
        size = int(remote_file.size)
        for path in self._model_cache_paths(remote_file):
            if path.exists() and (size <= 0 or path.stat().st_size == size):
                return str(path)
        return None

    def _find_cached_model_by_title(
        self, sources: list[RemoteMediaSource], *, cover_loaded: bool = False
    ) -> str | None:
        """Resolve a stored print by title only after filename and direct FTPS misses.

        FTPS can check only local files. On TCP 6000 check the printer's metadata
        as well, since an uncached reslice can make a cached match ambiguous.
        """
        stamp = job_identity(self)
        if not self._client.model_download_enabled:
            return None
        title = html.unescape(self._subtask_name or "").strip()
        if not title:
            return None

        remote_files = self._list_remote_models(sources)
        if self._select_model_files(remote_files, self._model_filenames_to_try()):
            # A file name does match, it just couldn't be downloaded. Don't guess another file.
            return None

        if stamp != job_identity(self):
            return None
        tcp = next(
            (item for item in sources if item.name == Tcp6000MediaSource.name), None
        )

        plate_match = re.search(
            r"(?:^|/)plate_(\d+)\.gcode$",
            (self.gcode_file or "").replace("\\", "/"),
            re.IGNORECASE,
        )
        if plate_match:
            plate = plate_match.group(1)
        else:
            plate = str(self.plate_idx) if self.plate_idx else ""

        # Different projects can share both a title and a plate number. Even a
        # unique cache hit may be the wrong file if the current one isn't cached.
        active_cover = None
        if plate and cover_loaded:
            try:
                active_cover = (
                    Path(self._client.cache_path) / "prints" / "active-cover.png"
                ).read_bytes()
            except OSError:
                return None

        if tcp is not None:
            directory = (self.gcode_file or "").replace("\\", "/").rpartition("/")[0]
            checksum_path = (
                f"{directory}/plate_{plate}.gcode.md5"
                if plate_match and directory
                else None
            )
            active_checksum = self._active_program_checksum(tcp, checksum_path)
            if stamp != job_identity(self):
                return None
            path = self._resolve_stored_model(
                tcp, remote_files, active_checksum, active_cover
            )
            if not path or stamp != job_identity(self):
                return None
            # A different slice can start with the same title and plate during the search.
            if checksum_path:
                latest = self._active_program_checksum(tcp, checksum_path)
                if latest != active_checksum:
                    return None
            return path if stamp == job_identity(self) else None

        matches: dict[frozenset[tuple[str, int]], str] = {}
        for remote_file in sort_newest_first(remote_files):
            path = self._cached_model_file(remote_file)
            if path is None:
                continue
            try:
                if model_title(path) != title:
                    continue
                if active_cover:
                    with ZipFile(path) as archive:
                        if archive.read(f"Metadata/plate_{plate}.png") != active_cover:
                            continue
                checksums = model_gcode_checksums(path, plate)
            except Exception as e:
                LOGGER.debug(f"Could not read the Title of {path}: {e}")
                continue
            if checksums:
                matches.setdefault(checksums, path)

        if not matches:
            LOGGER.debug(
                f"No cached 3mf has the Title '{title}' and the printing plate"
            )
            return None
        if len(matches) > 1:
            LOGGER.debug(
                f"Several different cached 3mf files have the Title '{title}', "
                f"not guessing: {list(matches.values())}"
            )
            return None

        path = next(iter(matches.values()))
        LOGGER.debug(f"Matched task name '{title}' to cached {path} by its 3mf Title")
        os.utime(path, None)
        return path

    def _active_program_checksum(
        self, source: Tcp6000MediaSource, path: str | None
    ) -> str | None:
        if path:
            data = self._read_active_metadata_file(source, path)
            if data and re.fullmatch(rb"[0-9a-fA-F]{32}", data.strip()):
                return data.strip().lower().decode("ascii")
        return None

    def _resolve_stored_model(
        self,
        source: Tcp6000MediaSource,
        remote_files: list[RemoteMediaFile],
        active_checksum: str | None,
        active_cover: bytes | None,
    ) -> str | None:
        """Reuse a verified cache hit or download at most one selected model."""
        if not hasattr(self, "_stored_model_lookup"):
            self._stored_model_lookup = StoredModelLookup()
        selection = self._stored_model_lookup.select(
            self,
            source,
            remote_files,
            active_checksum=active_checksum,
            active_cover=active_cover,
        )
        if selection is None or selection.job != job_identity(self):
            return None

        # A filename and size alone cannot distinguish a replaced slice.
        cached = self._cached_model_file(selection.file)
        if cached:
            try:
                selection.validate_archive(cached, active_cover)
            except Exception as error:
                LOGGER.debug("Stored model cache mismatch: %s", type(error).__name__)
            else:
                os.utime(cached, None)
                return cached if selection.job == job_identity(self) else None

        if selection.job != job_identity(self):
            return None
        path = self._download_model_file_from_remote(
            source, selection.file, force_download=True
        )
        if path is None:
            return None
        try:
            selection.validate_archive(path, active_cover)
        except Exception as error:
            LOGGER.debug(
                "Stored model changed during download: %s", type(error).__name__
            )
            return None
        return path if selection.job == job_identity(self) else None

    def _list_remote_models(
        self, sources: list[RemoteMediaSource]
    ) -> list[RemoteMediaFile]:
        return self._collect_remote_files(
            sources,
            media_type="model",
            extensions=[".3mf"],
            ftps_search_paths=self.ftp_search_paths,
        )

    def _attempt_remote_model_download(
        self,
        sources: list[RemoteMediaSource],
        allow_newest_fallback: bool = True,
    ) -> str | None:
        filenames_to_try = self._model_filenames_to_try()
        remote_files = self._list_remote_models(sources)
        selected_files = self._select_model_files(
            remote_files,
            filenames_to_try,
            allow_newest_fallback=allow_newest_fallback,
        )
        if not selected_files:
            return None

        for selected in selected_files:
            source = next(
                (item for item in sources if item.name == selected.source), None
            )
            if source is None:
                LOGGER.debug(
                    f"No media source object found for selected model source {selected.source}"
                )
                continue
            if not self._remote_file_is_stable(
                source,
                selected,
                media_type="model",
                extensions=[".3mf"],
                ftps_search_paths=self.ftp_search_paths,
            ):
                continue

            result = self._download_model_file_from_remote(source, selected)
            if result is not None:
                return result

        return None

    # The cached files also include the file size appended to them so that new prints of the same model
    # filename but different settings can be cached independently. This keeps the print history truer and
    # allows reprints of earlier prints that had the same name.
    #
    # The legacy caching approach just put them in a matching path in the local cache for
    # the printer. If we encounter that, we move the files to the new size-based subdirectory.
    def _attempt_ftp_download_of_file(self, ftp, file_path, progress_callback=None):
        if "Metadata" in file_path:
            # This is a ram drive on the X1 and is not accessible via FTP
            return None

        cache_root = os.path.join(self._client.cache_path, "prints")

        try:
            LOGGER.debug(f"Looking for '{file_path}'")
            size = int(ftp.size(file_path))
            LOGGER.debug(f"File exists. Size: {size} bytes.")

            relative_path = Path(file_path.lstrip("/"))
            subdir = relative_path.parent
            filename = relative_path.name

            if filename.startswith(f"{size}-"):
                # Craft legacy cache filepath for backwards compatibility:
                cache_file_path = Path(cache_root) / subdir / filename
                cache_file_path_legacy = (
                    Path(cache_root) / subdir / filename.removeprefix(f"{size}-")
                )
            else:
                cache_file_path = Path(cache_root) / subdir / f"{size}-{filename}"
                cache_file_path_legacy = Path(cache_root) / subdir / filename

            # Ensure the directory exists
            cache_file_path.parent.mkdir(parents=True, exist_ok=True)

            # First check the new cache file path:
            if cache_file_path.exists() and cache_file_path.stat().st_size == size:
                LOGGER.debug(f"File already in cache: {cache_file_path}")
                # Update last edited time to refresh its cache lifetime and print order in history.
                os.utime(cache_file_path, None)
                return str(cache_file_path)

            # Check the legacy path second for backwards compatibility.
            if (
                cache_file_path_legacy.exists()
                and cache_file_path_legacy.stat().st_size == size
            ):
                LOGGER.debug(f"File already in cache: {cache_file_path_legacy}")
                # File exists but in the old naming scheme. Move files to new location.
                extensions = [
                    ".3mf",
                    ".gcode",
                    ".png",
                    ".slice_info.config",
                ]
                # Base path without the final suffix (so we can swap extensions)
                for extension in extensions:
                    src = cache_file_path_legacy.with_suffix("").with_suffix(extension)
                    dst = cache_file_path.with_suffix("").with_suffix(extension)
                    if src.exists():
                        LOGGER.debug(f"Moving {src} -> {dst}")
                        try:
                            shutil.move(str(src), str(dst))
                        except Exception as e:
                            LOGGER.debug(f"Failed moving {src} -> {dst}: {e}")

                # Update last edited time to refresh it's cache lifetime and print order in history.
                os.utime(cache_file_path, None)
                return str(cache_file_path)

            # Download to cache with progress tracking
            total_downloaded = 0
            start_time = time.time()
            last_log_percentage = 0

            self._ftp_download_percentage = 0

            def download_progress_callback(data):
                nonlocal total_downloaded, last_log_percentage
                try:
                    total_downloaded += len(data)
                    percentage = int((total_downloaded / size) * 100)

                    # Only log when the percentage changes.
                    if last_log_percentage != percentage:
                        LOGGER.debug(
                            f"FTP download progress: {percentage:.0f}% ({total_downloaded // 1024}/{size // 1024} KB)"
                        )
                        self._ftp_download_percentage = int(percentage)
                        last_log_percentage = percentage
                        self._client.callback("event_printer_data_update")

                    if progress_callback:
                        progress_callback(percentage)
                except Exception as e:
                    LOGGER.debug(f"Error in progress callback: {e}")
                    # Don't let progress callback errors break the download

            with open(str(cache_file_path), "wb") as f:
                # Create a wrapper function that combines file writing and progress tracking
                def write_with_progress(data):
                    f.write(data)
                    download_progress_callback(data)

                ftp.retrbinary(f"RETR {file_path}", write_with_progress)
                f.flush()

            # Calculate download statistics
            self._ftp_download_percentage = 100
            end_time = time.time()
            download_time = end_time - start_time
            download_speed = size / download_time if download_time > 0 else 0

            LOGGER.debug(
                f"Successfully downloaded '{file_path}' to cache. Time: {download_time:.0f}s, Speed: {download_speed / 1024:.0f} KB/s"
            )
            return str(cache_file_path)

        except ftplib.error_perm as e:
            if "550" not in str(e.args):  # 550 is unavailable.
                LOGGER.debug(f"Failed to download model at '{file_path}': {e}")
            self._end_failed_model_download()
        except Exception as e:
            LOGGER.debug(f"Unexpected exception at '{file_path}': {type(e)} Args: {e}")
            self._end_failed_model_download()
        return None

    ftp_search_paths = ["/cache/", "/"]

    def _attempt_ftp_download_of_file_from_search_path(self, ftp, filename):
        for path in self.ftp_search_paths:
            file_path = f"{path}{filename.lstrip('/')}"
            result = self._attempt_ftp_download_of_file(ftp, file_path)
            if result is not None:
                return result
        return None

    def _attempt_ftp_download(self, ftp) -> str | None:

        filenames_to_try = []

        # First test if the subtaskname exists as a 3mf
        if self._subtask_name != "":
            if self._subtask_name.endswith(".3mf"):
                filenames_to_try.append(self._subtask_name)
            else:
                filenames_to_try.append(f"{self._subtask_name}.3mf")
                filenames_to_try.append(f"{self._subtask_name}.gcode.3mf")

        # If we didn't find it then try the gcode file
        if (self.gcode_file != "") and (self._subtask_name != self.gcode_file):
            if self.gcode_file.endswith(".3mf"):
                filenames_to_try.append(self.gcode_file)
            else:
                filenames_to_try.append(f"{self.gcode_file}.3mf")
                filenames_to_try.append(f"{self.gcode_file}.gcode.3mf")

        # Try each candidate filename in order
        for filename in filenames_to_try:
            model_file = self._attempt_ftp_download_of_file_from_search_path(
                ftp, filename=filename
            )
            if model_file is not None:
                return model_file

        if self._subtask_name == "":
            # Fall back to find the latest file by timestamp but only if we don't have a subtask name set - printer must have been rebooted.
            LOGGER.debug("Falling back to searching for latest 3mf file.")
            model_path = self._find_latest_file(ftp, self.ftp_search_paths, [".3mf"])
            if model_path is not None:
                model_file_path = self._attempt_ftp_download_of_file(ftp, model_path)
                return model_file_path

        return None

    def _find_latest_file(self, ftp, search_paths, extensions: list):
        # Look for the newest file with extension in directory.
        from .media_sources import _parse_ftp_list_line

        file_list = []

        def parse_line(path: str, line: str):
            # Example line content:
            # -rw-r--r--    1 1000     1000      1632221 Jun 17  2025 video_2025-06-17_12-12-18.mp4
            # -rw-r--r--    1 1000     1000      1640240 Jun 18 00:27 video_2025-06-17_14-48-33.mp4
            # (retrieved on 12/16/2025)
            remote_file = _parse_ftp_list_line("model", path, line, extensions)
            if remote_file is None:
                return None
            return remote_file.modified, remote_file.path

        # Attempt to find the model in one of many known directories
        for path in search_paths:
            try:
                LOGGER.debug(f"Looking for latest {extensions} file in {path}")
                ftp.retrlines(
                    f"LIST {path}",
                    lambda line, path=path: (
                        file_list.append(file)
                        if (file := parse_line(path, line)) is not None
                        else None
                    ),
                )
                LOGGER.debug(f"Completed FTP list for {path}")
            except Exception as e:
                LOGGER.error(f"FTP list Exception. Type: {type(e)} Args: {e}")
                pass

        if not file_list:
            return None
        timestamp, latest_path = max(file_list, key=lambda file: file[0])
        LOGGER.debug(f"Found latest file {latest_path} with timestamp {timestamp}")
        return latest_path

    async def async_prune_print_history_files(self):
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(None, self.prune_print_history_files)

    def prune_print_history_files(self):
        if self._client._test_mode:
            return
        self._prune_print_history(
            keep=self._client._print_cache_count,
            max_bytes=self._client._print_cache_max_mb * 1024 * 1024,
        )

    async def async_prune_timelapse_files(self):
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(None, self.prune_timelapse_files)

    def prune_timelapse_files(self):
        if self._client._test_mode:
            return
        LOGGER.debug("Pruning timelapse history")
        self._prune_timelapses(keep=self._client._timelapse_cache_count)

    async def async_clear_print_history_files(self):
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(None, self.clear_print_history_files)

    def clear_print_history_files(self):
        """Delete every cached print model and its extracted sidecars, ignoring print_cache_count."""
        LOGGER.info("Clearing cached print history")
        self._prune_print_history(keep=0)

    async def async_clear_timelapse_files(self):
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(None, self.clear_timelapse_files)

    def clear_timelapse_files(self):
        """Delete every cached timelapse video and thumbnail, ignoring timelapse_cache_count."""
        LOGGER.info("Clearing cached timelapses")
        self._prune_timelapses(keep=0)

    def _prune_print_history(self, keep: int, max_bytes: int = 0):
        cache_dir = os.path.join(self._client.cache_path, "prints")
        self._prune_old_files(
            directory=cache_dir,
            extensions=PRINT_CACHE_EXTENSIONS,
            keep=keep,
            extra_extensions=PRINT_CACHE_SIDECAR_EXTENSIONS,
            max_bytes=max_bytes,
        )
        gcode_to_keep = (
            1 if (keep != 0 and self._client.settings.get("download_gcode")) else 0
        )
        self._prune_old_files(
            directory=cache_dir, extensions=[".gcode"], keep=gcode_to_keep
        )

    def _prune_timelapses(self, keep: int):
        cache_file_path = os.path.join(self._client.cache_path, "timelapse")
        self._prune_old_files(
            directory=cache_file_path,
            extensions=TIMELAPSE_CACHE_EXTENSIONS,
            keep=keep,
            extra_extensions=TIMELAPSE_CACHE_SIDECAR_EXTENSIONS,
        )
        self._refresh_last_timelapse_path(Path(cache_file_path))

    def _refresh_last_timelapse_path(self, timelapse_dir: Path):
        """Keep last_timelapse_path pointing at a file that exists.

        Pruning can delete the file, and after a restart nothing has been downloaded yet, so
        fall back to the newest timelapse already in the cache.
        """
        if self.last_timelapse_path is not None and os.path.isfile(
            self.last_timelapse_path
        ):
            return

        newest = None
        if timelapse_dir.is_dir():
            videos = [
                path
                for path in timelapse_dir.rglob("*")
                if path.is_file() and path.suffix.lower() in (".mp4", ".avi", ".mov")
            ]
            if videos:
                newest = str(max(videos, key=lambda path: path.stat().st_mtime))

        if newest != self.last_timelapse_path:
            self.last_timelapse_path = newest
            self._client.callback("event_printer_data_update")

    def _cleanup_stale_part_files(
        self, dir_path: Path, older_than_seconds: int = 24 * 60 * 60
    ) -> int:
        cutoff_time = time.time() - older_than_seconds
        deleted_count = 0
        for part_file in dir_path.rglob("*.part"):
            if not part_file.is_file():
                continue
            try:
                if os.path.getmtime(part_file) >= cutoff_time:
                    continue
                os.remove(part_file)
                deleted_count += 1
                LOGGER.debug(f"Deleted stale partial download: {part_file}")
            except Exception as e:
                LOGGER.error(
                    f"Failed to delete stale partial download {part_file}: {e}"
                )
        return deleted_count

    @staticmethod
    def _cache_entry_size(primary_file: Path, extra_extensions: list[str]) -> int:
        """Size in bytes of a cached file plus any sidecars that are pruned with it."""
        size = 0
        base_name = os.path.splitext(primary_file)[0]
        for path in [str(primary_file)] + [base_name + ext for ext in extra_extensions]:
            try:
                size += os.path.getsize(path)
            except OSError:
                pass
        return size

    def _prune_old_files(
        self,
        directory: str,
        extensions: list[str],
        keep: int,
        extra_extensions=None,
        max_bytes: int = 0,
    ):
        dir_path = Path(directory)
        if not dir_path.is_dir():
            return

        self._cleanup_stale_part_files(dir_path)

        if keep == -1 and max_bytes <= 0:
            # Cache pruning is disabled.
            LOGGER.debug("Skipping as pruning is disabled.")
            return

        if extra_extensions is None:
            extra_extensions = []

        LOGGER.debug(f"{dir_path}")

        extension_set = {extension.lower() for extension in extensions}

        # Get list of files matching the provided list of extensions
        matching_files = [
            f
            for f in dir_path.rglob("*")
            if f.is_file() and f.suffix.lower() in extension_set
        ]

        # Sort files by last modification time, newest first
        matching_files.sort(key=lambda x: os.path.getmtime(x), reverse=True)

        # Files to delete: those beyond the 'keep' most recent (-1 keeps any number)
        if keep == -1:
            kept_files, old_files = matching_files, []
        else:
            kept_files, old_files = matching_files[:keep], matching_files[keep:]

        LOGGER.debug(
            f"Keeping up to {keep} files. Deleting {len(old_files)} excess files."
        )

        if max_bytes > 0:
            # Also enforce a total size limit across each kept file and its sidecars. The newest
            # file is always kept so the active print's model is never removed.
            total_bytes = 0
            for index, primary_file in enumerate(kept_files):
                total_bytes += self._cache_entry_size(primary_file, extra_extensions)
                if index > 0 and total_bytes > max_bytes:
                    over_limit = kept_files[index:]
                    LOGGER.debug(
                        f"Cache exceeds {max_bytes} bytes. Deleting {len(over_limit)} more files."
                    )
                    old_files = over_limit + old_files
                    break

        for primary_file in old_files:
            try:
                os.remove(primary_file)
                LOGGER.debug(f"Deleted: {primary_file}")
            except Exception as e:
                LOGGER.error(f"Failed to delete {primary_file}: {e}")
                continue

            # Get base name without extension
            base_name = os.path.splitext(primary_file)[0]

            # Delete associated files with alternate extensions
            for ext in extra_extensions:
                assoc_file = base_name + ext
                if os.path.exists(assoc_file):
                    try:
                        os.remove(assoc_file)
                        LOGGER.debug(f"Deleted associated: {assoc_file}")
                    except Exception as e:
                        LOGGER.error(f"Failed to delete associated {assoc_file}: {e}")

    def _timelapse_cache_path(self, remote_file: RemoteMediaFile) -> Path:
        if remote_file.source == Ftps990MediaSource.name:
            return Path(self._client.cache_path) / remote_file.path.lstrip("/")

        storage_segment = storage_cache_segment(remote_file.storage)
        return (
            Path(self._client.cache_path)
            / "timelapse"
            / storage_segment
            / remote_file.basename
        )

    def _download_timelapse_thumbnail(
        self,
        source: RemoteMediaSource,
        remote_file: RemoteMediaFile,
        local_file_path: Path,
    ) -> None:
        filename_without_extension, _ = os.path.splitext(remote_file.basename)
        thumbnail_filename = f"{filename_without_extension}.jpg"
        thumbnail_local_path = local_file_path.parent / thumbnail_filename
        if thumbnail_local_path.exists():
            return

        remote_dir = os.path.dirname(remote_file.path.replace("\\", "/"))
        if remote_dir:
            thumbnail_path = f"{remote_dir}/thumbnail/{thumbnail_filename}"
        else:
            thumbnail_path = f"thumbnail/{thumbnail_filename}"

        thumbnail_remote = RemoteMediaFile(
            name=thumbnail_filename,
            path=thumbnail_path,
            size=0,
            media_type="timelapse",
            source=remote_file.source,
            storage=remote_file.storage,
            modified=remote_file.modified,
        )

        try:
            LOGGER.debug(f"Downloading timelapse thumbnail '{thumbnail_path}'")
            self._download_remote_file_atomic(
                source, thumbnail_remote, thumbnail_local_path
            )
        except Exception as e:
            LOGGER.debug(
                f"Failed to download timelapse thumbnail {thumbnail_path}: {type(e)} Args: {e}"
            )

    def _download_timelapse(self):
        # If we are running in connection test mode, skip updating the last print task data.
        if self._client._test_mode:
            return
        if not self._client.ftp_enabled:
            return
        if self._client._timelapse_cache_count == 0:
            return
        thread = threading.Thread(target=self._async_download_timelapse, daemon=True)
        thread.start()

    def _async_download_timelapse(self):
        current_thread = threading.current_thread()
        current_thread.name = (
            f"{self._client._device.info.device_type}-Media-{threading.get_native_id()}"
        )
        start_time = datetime.now()
        LOGGER.debug("Downloading latest timelapse from remote media sources")

        sources = self._remote_media_sources()
        try:
            video_extensions = [".mp4", ".avi", ".mov"]
            candidates = self._collect_remote_files(
                sources,
                media_type="timelapse",
                extensions=video_extensions,
                ftps_search_paths=["/timelapse"],
            )
            if not candidates:
                LOGGER.debug("No remote timelapse candidates found.")
            else:
                download_errors: list[str] = []
                selected_aliases = self._remote_file_aliases(candidates, candidates[0])
                for remote_file in selected_aliases:
                    source = next(
                        (item for item in sources if item.name == remote_file.source),
                        None,
                    )
                    if source is None:
                        LOGGER.debug(
                            f"No media source object found for selected timelapse source {remote_file.source}"
                        )
                        continue
                    if not self._remote_file_is_stable(
                        source,
                        remote_file,
                        media_type="timelapse",
                        extensions=video_extensions,
                        ftps_search_paths=["/timelapse"],
                        wait_seconds=2.0,
                    ):
                        continue

                    try:
                        local_file_path = self._timelapse_cache_path(remote_file)
                        should_download = False
                        if local_file_path.exists():
                            local_file_size = local_file_path.stat().st_size
                            if (
                                remote_file.size > 0
                                and local_file_size == remote_file.size
                            ):
                                LOGGER.debug("Timelapse file found in cache.")
                                os.utime(local_file_path, None)
                            else:
                                LOGGER.debug(
                                    f"Timelapse file size differs (local: {local_file_size}, "
                                    f"remote: {remote_file.size}). Re-downloading."
                                )
                                should_download = True
                        else:
                            LOGGER.debug(
                                "Timelapse file doesn't exist locally. Downloading."
                            )
                            should_download = True

                        if should_download:
                            LOGGER.debug(
                                f"Downloading timelapse '{remote_file.path}' from "
                                f"{remote_file.source}/{remote_file.storage}"
                            )
                            last_percentage = -1
                            last_progress_time: float | None = None

                            def download_progress_callback(percentage: int) -> None:
                                nonlocal last_percentage, last_progress_time
                                if last_percentage == percentage:
                                    return

                                current_time = time.monotonic()
                                if (
                                    percentage < 100
                                    and last_progress_time is not None
                                    and current_time - last_progress_time
                                    < MODEL_DOWNLOAD_PROGRESS_INTERVAL
                                ):
                                    return

                                LOGGER.debug(
                                    f"Timelapse download progress: {percentage:.0f}%"
                                )
                                last_percentage = percentage
                                last_progress_time = current_time

                            self._download_remote_file_atomic(
                                source,
                                remote_file,
                                local_file_path,
                                progress_callback=download_progress_callback,
                            )
                            download_progress_callback(100)

                        self._download_timelapse_thumbnail(
                            source, remote_file, local_file_path
                        )
                        self.last_timelapse_path = str(local_file_path)
                        LOGGER.debug(
                            f"Latest timelapse available at '{self.last_timelapse_path}'"
                        )
                        self._client.callback("event_timelapse_downloaded")
                        break
                    except Exception as e:
                        LOGGER.debug(
                            f"Failed downloading timelapse {remote_file.path} from "
                            f"{remote_file.source}/{remote_file.storage}: {type(e)} Args: {e}"
                        )
                        download_errors.append(
                            f"{remote_file.source}/{remote_file.storage}: {type(e).__name__}: {e}"
                        )
                else:
                    if download_errors:
                        LOGGER.warning(
                            f"Could not download timelapse '{candidates[0].name}' from the printer "
                            f"({'; '.join(download_errors)})."
                        )
        finally:
            self._close_remote_media_sources(sources)

        end_time = datetime.now()

        self.prune_timelapse_files()

        LOGGER.debug(
            f"Done downloading timelapse from remote media. Elapsed time = {(end_time - start_time).seconds}s"
        )

    def _update_task_data(self):
        self._loaded_model_data = True

        # If we are running in connection test mode, skip updating the last print task data.
        if self._client._test_mode:
            return

        self._download_task_data_from_cloud()
        if self._client.model_download_enabled:
            self._download_task_data_from_printer()

    def _download_task_data_from_printer(self):
        if self._ftpThread is None:
            # Only start a new thread if there
            LOGGER.debug("Starting remote media thread.")
            self._ftpThread = threading.Thread(
                target=self._async_download_task_data_from_printer,
                daemon=True,
            )
            self._ftpThread.start()
        else:
            LOGGER.debug("Remote media thread already running.")
            self._ftpRunAgain = True

    def _clear_model_data(self):
        LOGGER.debug("Clearing model data")
        self._loaded_model_data = False
        self._task_data = None
        self._model_metadata_loaded = False
        self._cloud_task_retries = 0
        self._next_cloud_task_retry_at = None
        self._client._device.cover_image.set_image(None)
        self._clear_pick_data()
        # These figures describe one specific job. If they survive and the next
        # print's 3mf is never found, the previous print's filament usage is
        # reported as this one's.
        self.print_weight = 0
        self.print_length = 0
        self._ams_print_weights = {}
        self._ams_print_lengths = {}
        self.gcode_file_downloaded = ""

    def _clear_pick_data(self):
        LOGGER.debug("Clearing pick data")
        self._client._device.pick_image.set_image(None)
        self._printable_objects = {}

    def _async_download_task_data_from_printer(self):
        current_thread = threading.current_thread()
        current_thread.name = (
            f"{self._client._device.info.device_type}-Media-{threading.get_native_id()}"
        )
        LOGGER.debug("Remote media thread starting.")

        try:
            while True:
                self._ftpRunAgain = False
                start_time = datetime.now()
                stamp = job_identity(self)
                result = self._async_download_task_data_from_printer_worker()
                if (
                    not result
                    and self._loaded_model_data
                    and stamp == job_identity(self)
                ):
                    # A thumbnail alone is not complete model metadata.
                    self._loaded_model_data = False
                    self._next_model_retry_at = time.monotonic() + 300
                if not self._ftpRunAgain:
                    break
                end_time = datetime.now()
                LOGGER.debug(
                    f"Remote media thread re-running. Elapsed time = {(end_time - start_time).seconds}s"
                )
        except Exception as e:
            LOGGER.error(f"Remote media thread failed with exception {e}")

        end_time = datetime.now()
        LOGGER.info(
            f"Remote media thread exiting. Elapsed time = {(end_time - start_time).seconds}s"
        )
        self._ftpThread = None

    def _try_active_cover_from_printer(self, sources: list[RemoteMediaSource]) -> bool:
        """Load the active print's plate thumbnail directly from the printer."""
        if not self.gcode_file or not self.plate_idx:
            return False

        metadata_dir = self.gcode_file.replace("\\", "/").rsplit("/", 1)[0]
        cover_path = f"{metadata_dir}/plate_{self.plate_idx}.png"

        for source in sources:
            if source.name != Tcp6000MediaSource.name:
                continue

            remote_file = RemoteMediaFile(
                name=os.path.basename(cover_path),
                path=cover_path,
                size=0,
                media_type="model",
                source=source.name,
                storage="",
            )
            local_path = Path(self._client.cache_path) / "prints" / "active-cover.png"

            try:
                self._download_remote_file_atomic(source, remote_file, local_path)
                data = local_path.read_bytes()
                if data:
                    self._client._device.cover_image.set_image(data)
                    LOGGER.debug(f"Loaded active cover directly from {cover_path}")
                    return True
            except Exception as e:
                LOGGER.debug(
                    f"Direct active cover lookup failed for {cover_path}: "
                    f"{type(e)} Args: {e}"
                )

        return False

    @staticmethod
    def _pick_image_names(*plates) -> list[str]:
        """Pick image filenames to look for, in order, ending with the single-plate pick_1.png."""
        names = []
        for plate in (*plates, "1"):
            if plate and f"pick_{plate}.png" not in names:
                names.append(f"pick_{plate}.png")
        return names

    def _read_active_metadata_file(
        self, source: RemoteMediaSource, remote_path: str
    ) -> bytes | None:
        """Read one file from the active print's Metadata directory over TCP 6000."""
        remote_file = RemoteMediaFile(
            name=os.path.basename(remote_path),
            path=remote_path,
            size=0,
            media_type="model",
            source=source.name,
            storage="",
        )
        local_path = (
            Path(self._client.cache_path) / "prints" / f"active-{remote_file.name}"
        )
        try:
            self._download_remote_file_atomic(source, remote_file, local_path)
            return local_path.read_bytes() or None
        except Exception as e:
            LOGGER.debug(
                f"Direct active metadata lookup failed for {remote_path}: {type(e)} Args: {e}"
            )
            return None

    def _try_active_metadata_from_printer(
        self, sources: list[RemoteMediaSource]
    ) -> bool:
        """Load the active print's pick image and slice info directly from the printer.

        The P2S (like the X1/H2) keeps the running job's Metadata on a RAM drive that FTPS
        can't see, so when no 3mf is found this is the only way to get the pick image.
        """
        if not self.gcode_file or not self.plate_idx:
            return False

        stamp = job_identity(self)
        metadata_dir = self.gcode_file.replace("\\", "/").rsplit("/", 1)[0]
        for source in sources:
            if source.name != Tcp6000MediaSource.name:
                continue

            pick_image_bytes = None
            for pick_name in self._pick_image_names(str(self.plate_idx)):
                pick_image_bytes = self._read_active_metadata_file(
                    source, f"{metadata_dir}/{pick_name}"
                )
                if stamp != job_identity(self):
                    return False
                if pick_image_bytes:
                    break

            slice_info_bytes = self._read_active_metadata_file(
                source, f"{metadata_dir}/slice_info.config"
            )
            if slice_info_bytes:
                project_settings_bytes = self._read_active_metadata_file(
                    source, f"{metadata_dir}/project_settings.config"
                )
                if project_settings_bytes:
                    try:
                        self._client.slicer_settings.learned.learn_from_project_settings(
                            project_settings_bytes
                        )
                    except Exception as e:
                        LOGGER.debug(
                            f"Failed to learn custom filaments from project_settings.config: {e}"
                        )
                plate_json_bytes = self._read_active_metadata_file(
                    source, f"{metadata_dir}/plate_{self.plate_idx}.json"
                )
                if self._parse_and_apply_model_metadata(
                    slice_info_bytes=slice_info_bytes,
                    plate_json_bytes=plate_json_bytes,
                    pick_image_bytes=pick_image_bytes,
                    expected_job=stamp,
                ):
                    LOGGER.debug(f"Loaded active metadata directly from {metadata_dir}")
                    return True

            if stamp != job_identity(self):
                return False
            if pick_image_bytes:
                # No usable slice info, so objects can't be named, but the image itself is still useful.
                self._client._device.pick_image.set_image(pick_image_bytes)
                LOGGER.debug(f"Loaded active pick image directly from {metadata_dir}")
                # Keep the image, but allow retries until slicer metadata is available.
                return False

        return False

    def _parse_and_apply_model_metadata(
        self,
        slice_info_bytes: bytes,
        cover_image_bytes: bytes | None = None,
        plate_json_bytes: bytes | None = None,
        pick_image_bytes: bytes | None = None,
        expected_job: tuple | None = None,
        downloaded_gcode_filename: str | None = None,
    ) -> bool:
        try:
            if expected_job is not None and expected_job != job_identity(self):
                return False
            weight = self.print_weight
            bed_type = self.print_bed_type
            objects = self._printable_objects
            slice_info = ElementTree.fromstring(slice_info_bytes)
            plate = slice_info.find("plate")
            # "Export all sliced file" writes one <plate> per sliced plate. Use the one MQTT says is
            # printing, falling back to the first plate as before when it isn't listed.
            if self.plate_idx:
                for candidate in slice_info.findall("plate"):
                    if (
                        candidate.find(
                            f"metadata[@key='index'][@value='{self.plate_idx}']"
                        )
                        is not None
                    ):
                        plate = candidate
                        break

            if plate is None:
                LOGGER.debug("No <plate> element found in slice_info.config")
                return False

            print_length = 0
            plate_number = None
            _printable_objects = {}
            filament_slots = self._filament_slot_indexes()
            filament_count = len(filament_slots)
            plate_filament_count = len(plate.findall("filament"))

            # Stage usage until the job and tray mapping have been rechecked.
            weights = {}
            lengths = {}

            if cover_image_bytes is not None:
                self._client._device.cover_image.set_image(cover_image_bytes)
                LOGGER.debug(
                    f"Cover image set successfully ({len(cover_image_bytes)} bytes)."
                )

            for metadata in plate:
                if metadata.get("key") == "index":
                    # Index is the plate number being printed
                    plate_number = metadata.get("value")
                    LOGGER.debug(f"Plate: {plate_number}")

                    if plate_json_bytes is not None:
                        try:
                            bed_type = json.loads(plate_json_bytes.decode("utf-8")).get(
                                "bed_type"
                            )
                        except Exception as e:
                            LOGGER.debug(f"Failed to parse plate json bed_type: {e}")

                elif metadata.get("key") == "weight":
                    LOGGER.debug(f"Weight: {metadata.get('value')}")
                    try:
                        # The XML attribute is a string; print_weight is a float everywhere else.
                        weight = float(metadata.get("value"))
                    except (TypeError, ValueError) as e:
                        LOGGER.error(f"Failed to parse print weight: {e}")
                elif metadata.get("key") == "prediction":
                    # Estimated print length in seconds
                    LOGGER.debug(f"Print time: {metadata.get('value')}s")
                elif metadata.tag == "object":
                    # Get the list of printable objects present on the plate before slicing.
                    # This includes hidden objects which need to be filtered out later.
                    if metadata.get("skipped") == "false":
                        _printable_objects[metadata.get("identify_id")] = metadata.get(
                            "name"
                        )
                elif metadata.tag == "filament":
                    try:
                        # Filament used for the current print job. The plate info contains filaments
                        # identified in the order they appear in the slicer. These IDs must be
                        # mapped to the AMS tray mappings provided by MQTT print.ams_mapping

                        # Zero-index the filament ID
                        filament_index = int(metadata.get("id")) - 1
                        log_label = "External spool"

                        # Filament count should be greater than the zero-indexed filament ID
                        if filament_count > filament_index:
                            ams_index = filament_slots[filament_index]
                            ams_name = (
                                ams_slot_name(ams_index)
                                if ams_index is not None
                                else None
                            )
                            if ams_name is not None:
                                # We add the filament as you can map multiple slicer filaments to the same physical filament.
                                weights[ams_index] = weights.get(
                                    ams_index, 0.0
                                ) + float(metadata.get("used_g"))
                                lengths[ams_index] = lengths.get(
                                    ams_index, 0.0
                                ) + float(metadata.get("used_m"))
                                log_label = ams_name
                            else:
                                LOGGER.debug(
                                    f"ams_mapping: {self.ams_mapping} mapping: {self._tray_mapping}"
                                )
                        elif plate_filament_count > 0:
                            # Multi filament print but the AMS mapping is unknown
                            # The data is only sent in the mqtt payload once and isn't part of the 'full' data so the integration must be
                            # live and listening to capture it.
                            LOGGER.debug(f"filament_index: {filament_index}")
                            log_label = "AMS Tray unknown"
                        else:
                            LOGGER.debug(
                                f"plate_filament_count: {plate_filament_count}"
                            )

                        LOGGER.debug(
                            f"{log_label}: {metadata.get('used_m')}m | {metadata.get('used_g')}g"
                        )

                        # Increase the total print length
                        print_length += float(metadata.get("used_m"))
                    except Exception as e:
                        LOGGER.error(f"Failed to parse filament data: {e}")

            if pick_image_bytes is not None and plate_number is not None:
                try:
                    self._client._device.pick_image.set_image(pick_image_bytes)
                    pick_image = Image.open(io.BytesIO(pick_image_bytes))
                    identify_ids = self._identify_objects_in_pick_image(
                        image=pick_image
                    )

                    # Filter the printable objects from slice_info.config, removing
                    # any that weren't identified in the pick image.
                    objects = {
                        identify_id: _printable_objects[identify_id]
                        for identify_id in identify_ids
                        if identify_id in _printable_objects
                    }
                except Exception as e:
                    LOGGER.error(f"Failed to extract pick image: {e}")

            if expected_job is not None and expected_job != job_identity(self):
                return False
            self._model_metadata_loaded = True
            self._ams_print_weights = weights
            self._ams_print_lengths = lengths
            self.print_weight = weight
            self.print_length = print_length
            self.print_bed_type = bed_type
            self._printable_objects = objects
            if downloaded_gcode_filename is not None:
                self.gcode_file_downloaded = downloaded_gcode_filename
            self._client.callback("event_printer_data_update")
            return True
        except Exception as e:
            LOGGER.error(f"Error parsing slice_info.config metadata: {e}")
            return False

    def _log_cloud_task_hint(self) -> None:
        """Say how to get the print figures when the printer won't hand over the job's file.

        H2D firmware keeps jobs sent from Bambu Studio on internal storage, which it won't list for
        the integration (#2417). The cloud task carries the same weight, cover and AMS usage.
        A local print, such as a job uploaded with "Send" and started on the touchscreen, has no
        cloud task, so signing in doesn't help there.
        """
        if self._print_type == "local":
            if self._no_cloud_task_hint_logged:
                return
            self._no_cloud_task_hint_logged = True
            LOGGER.warning(
                "Couldn't read this print's file from the printer, and a print started on the printer "
                "or sent over LAN has no Bambu Cloud print task, so print weight, cover image and filament "
                "usage stay empty. To get them, print from a USB stick or SD card, or start the job with "
                "Print in Bambu Studio while the integration is signed in to Bambu Cloud."
            )
            return
        if self._cloud_task_hint_logged or self._client.bambu_cloud.auth_token != "":
            return
        self._cloud_task_hint_logged = True
        LOGGER.warning(
            "Couldn't read this print's file from the printer, so print weight, cover image and filament "
            "usage stay empty. Sign in to Bambu Cloud in the integration's options to get them from the "
            "cloud print task instead."
        )

    def _attempt_direct_metadata_download(self) -> bool:
        """Attempt to download slice_info.config and plate image directly via FTPS (e.g. for P1/P2/A1 printers in LAN mode)."""
        stamp = job_identity(self)
        ftp = None
        try:
            ftp = self._client.ftp_connection()
            metadata_dirs = ["/data/Metadata", "/Metadata"]
            target_dir = None
            files = []

            for mdir in metadata_dirs:
                try:
                    ftp.cwd(mdir)
                    target_dir = mdir
                    files = ftp.nlst()
                    break
                except Exception:
                    continue

            if not target_dir or not files:
                LOGGER.debug("No Metadata directory found on printer via FTPS.")
                return False

            slice_info_file = next(
                (f for f in files if f.endswith("slice_info.config")), None
            )
            if not slice_info_file:
                LOGGER.debug(f"slice_info.config not found in {target_dir}")
                return False

            slice_info_buf = io.BytesIO()
            ftp.retrbinary(f"RETR {slice_info_file}", slice_info_buf.write)
            slice_info_bytes = slice_info_buf.getvalue()

            plate_elem = ElementTree.fromstring(slice_info_bytes).find("plate")
            plate_number = None
            if plate_elem is not None:
                for meta in plate_elem:
                    if meta.get("key") == "index":
                        plate_number = meta.get("value")
                        break

            active_plate = str(self.plate_idx) if self.plate_idx else plate_number
            cover_png_file = None
            if active_plate and f"plate_{active_plate}.png" in files:
                cover_png_file = f"plate_{active_plate}.png"
            elif plate_number and f"plate_{plate_number}.png" in files:
                cover_png_file = f"plate_{plate_number}.png"
            elif "plate_1.png" in files:
                cover_png_file = "plate_1.png"
            else:
                cover_png_file = next(
                    (f for f in files if f.startswith("plate_") and f.endswith(".png")),
                    None,
                )

            cover_image_bytes = None
            if cover_png_file:
                try:
                    cover_buf = io.BytesIO()
                    ftp.retrbinary(f"RETR {cover_png_file}", cover_buf.write)
                    cover_image_bytes = cover_buf.getvalue()
                except Exception as e:
                    LOGGER.debug(f"Failed to download {cover_png_file}: {e}")

            target_plate = plate_number or active_plate or "1"
            plate_json_bytes = None
            target_plate_json = f"plate_{target_plate}.json"
            if target_plate_json in files:
                try:
                    pjson_buf = io.BytesIO()
                    ftp.retrbinary(f"RETR {target_plate_json}", pjson_buf.write)
                    plate_json_bytes = pjson_buf.getvalue()
                except Exception as e:
                    LOGGER.debug(f"Failed to download {target_plate_json}: {e}")

            if "project_settings.config" in files:
                try:
                    settings_buf = io.BytesIO()
                    ftp.retrbinary("RETR project_settings.config", settings_buf.write)
                    self._client.slicer_settings.learned.learn_from_project_settings(
                        settings_buf.getvalue()
                    )
                except Exception as e:
                    LOGGER.debug(
                        f"Failed to learn custom filaments from project_settings.config: {e}"
                    )

            pick_image_bytes = None
            # Like the cover, single-plate exports can name the pick image pick_1.png
            # whatever the plate index is.
            target_pick = next(
                (
                    name
                    for name in self._pick_image_names(target_plate, active_plate)
                    if name in files
                ),
                None,
            )
            if target_pick:
                try:
                    pick_buf = io.BytesIO()
                    ftp.retrbinary(f"RETR {target_pick}", pick_buf.write)
                    pick_image_bytes = pick_buf.getvalue()
                except Exception as e:
                    LOGGER.debug(f"Failed to download {target_pick}: {e}")

            return self._parse_and_apply_model_metadata(
                slice_info_bytes=slice_info_bytes,
                cover_image_bytes=cover_image_bytes,
                plate_json_bytes=plate_json_bytes,
                pick_image_bytes=pick_image_bytes,
                expected_job=stamp,
            )
        except Exception as e:
            LOGGER.debug(f"Direct metadata download failed: {type(e)} Args: {e}")
            return False
        finally:
            if ftp:
                try:
                    ftp.quit()
                except Exception:
                    pass

    def _async_download_task_data_from_printer_worker(self):
        stamp = job_identity(self)
        model_file_path = None
        cover_loaded = False
        sources = self._remote_media_sources()
        try:
            cover_loaded = self._try_active_cover_from_printer(sources)
            for i in range(1, 13):
                if stamp != job_identity(self):
                    return False
                model_file_path = self._attempt_remote_model_download(
                    sources,
                    allow_newest_fallback=not cover_loaded,
                )
                if model_file_path is not None:
                    break

                if not self._client._device.supports_feature(
                    Features.SUPPORTS_EARLY_FTP_DOWNLOAD
                ):
                    # The X1 has a weird behavior where the downloaded file doesn't exist for several seconds into the RUNNING phase and even
                    # then it is still being downloaded in place so we might try to grab it mid-download and get a corrupt file. Try 13 times
                    # 5 seconds apart over 60s.
                    if i != 12:
                        LOGGER.debug("Sleeping 5s for X1/H2/P2 retry")
                        time.sleep(5)
                        LOGGER.debug(f"Try #{i + 1} for X1/H2/P2")
                        # Retry active cover if TCP 6000 wasn't available on first attempt
                        if not cover_loaded:
                            cover_loaded = self._try_active_cover_from_printer(sources)
                else:
                    break

            if stamp != job_identity(self):
                return False
            metadata_loaded = False
            if model_file_path is None:
                LOGGER.debug(
                    "No model .3mf file found. Attempting direct metadata download from printer..."
                )
                # FTPS first, then a 3mf with the job's Title, then the active job's Metadata over
                # TCP 6000, which can be the pick image alone. The last two need the sources still open.
                metadata_loaded = self._attempt_direct_metadata_download()
                if stamp != job_identity(self):
                    return False
                if not metadata_loaded:
                    model_file_path = self._find_cached_model_by_title(
                        sources, cover_loaded=cover_loaded
                    )
                if stamp != job_identity(self):
                    return False
                if not metadata_loaded and model_file_path is None:
                    metadata_loaded = self._try_active_metadata_from_printer(sources)
        finally:
            self._close_remote_media_sources(sources)

        if stamp != job_identity(self):
            return False
        if model_file_path is None:
            if metadata_loaded:
                LOGGER.info("Direct metadata download from printer succeeded.")
                self.prune_print_history_files()
                return True
            LOGGER.debug("Direct metadata download also failed.")
            self._log_cloud_task_hint()
            if not cover_loaded:
                self._next_model_retry_at = time.monotonic() + 300
                self._loaded_model_data = False
            self.prune_print_history_files()
            return False

        result = False
        downloaded_gcode_filename = None

        try:
            LOGGER.debug(f"File size is {os.path.getsize(model_file_path)} bytes")

            model_dir = os.path.dirname(model_file_path)

            # Open the 3mf zip archive
            with ZipFile(model_file_path) as archive:
                try:
                    self._client.slicer_settings.learned.learn_from_3mf(archive)
                except Exception as e:
                    LOGGER.error(f"Failed to learn custom filaments from 3mf: {e}")
                slice_info_bytes = archive.read("Metadata/slice_info.config")
                slice_info = ElementTree.fromstring(slice_info_bytes)
                plate = slice_info.find("plate")
                if self.plate_idx:
                    for candidate in slice_info.findall("plate"):
                        if (
                            candidate.find(
                                f"metadata[@key='index'][@value='{self.plate_idx}']"
                            )
                            is not None
                        ):
                            plate = candidate
                            break

                plate_number = None
                if plate is not None:
                    for meta in plate:
                        if meta.get("key") == "index":
                            plate_number = meta.get("value")
                            break

                active_plate_number = (
                    str(self.plate_idx) if self.plate_idx else plate_number
                )
                namelist_map = {name.lower(): name for name in archive.namelist()}

                candidates = []
                if active_plate_number:
                    candidates.append(f"Metadata/plate_{active_plate_number}.png")
                if plate_number and plate_number != active_plate_number:
                    candidates.append(f"Metadata/plate_{plate_number}.png")
                candidates.append("Metadata/plate_1.png")

                cover_entry_name = None
                for c in candidates:
                    if c.lower() in namelist_map:
                        cover_entry_name = namelist_map[c.lower()]
                        break

                if not cover_entry_name:
                    for name in archive.namelist():
                        nl = name.lower()
                        if (
                            nl.endswith(".png")
                            and ("plate" in nl or "cover" in nl)
                            and "pick" not in nl
                        ):
                            cover_entry_name = name
                            break

                cover_image_bytes = None
                if cover_entry_name:
                    try:
                        cover_image_bytes = archive.read(cover_entry_name)
                        LOGGER.debug(
                            f"Read cover image ({len(cover_image_bytes)} bytes) from {cover_entry_name}"
                        )
                        cover_filename = (
                            os.path.splitext(os.path.basename(model_file_path))[0]
                            + ".png"
                        )
                        cover_path = os.path.join(model_dir, cover_filename)
                        with open(cover_path, "wb") as f:
                            f.write(cover_image_bytes)
                        LOGGER.debug(f"Cover image saved to: {cover_path}")
                    except Exception as e:
                        LOGGER.error(f"Failed to save cover image: {e}")

                target_plate = plate_number or active_plate_number or "1"
                plate_json_bytes = None
                for jc in [
                    f"Metadata/plate_{target_plate}.json",
                    f"Metadata/plate_{active_plate_number}.json",
                    "Metadata/plate_1.json",
                ]:
                    if jc and jc.lower() in namelist_map:
                        plate_json_bytes = archive.read(namelist_map[jc.lower()])
                        break

                pick_image_bytes = None
                for pick_name in self._pick_image_names(
                    target_plate, active_plate_number
                ):
                    pc = f"Metadata/{pick_name}"
                    if pc.lower() in namelist_map:
                        pick_image_bytes = archive.read(namelist_map[pc.lower()])
                        break

                if self._client.settings.get("download_gcode"):
                    if plate_number:
                        try:
                            gcode_entry = f"Metadata/plate_{plate_number}.gcode"
                            if gcode_entry in archive.namelist():
                                gcode_filename = (
                                    os.path.splitext(os.path.basename(model_file_path))[
                                        0
                                    ]
                                    + ".gcode"
                                )
                                gcode_path = os.path.join(model_dir, gcode_filename)
                                with (
                                    archive.open(gcode_entry) as ge,
                                    open(gcode_path, "wb") as tp,
                                ):
                                    shutil.copyfileobj(ge, tp)
                                    downloaded_gcode_filename = gcode_filename
                        except Exception as e:
                            downloaded_gcode_filename = "ERROR"
                            LOGGER.error(
                                f"Error while extracting gcode zip entry to target path: {repr(e)}"
                            )

                try:
                    slice_info_filename = (
                        os.path.splitext(os.path.basename(model_file_path))[0]
                        + ".slice_info.config"
                    )
                    slice_info_path = os.path.join(model_dir, slice_info_filename)
                    with open(slice_info_path, "wb") as f:
                        f.write(slice_info_bytes)
                except Exception as e:
                    LOGGER.error(f"Failed to save slice_info.config: {e}")

                if stamp != job_identity(self):
                    return False
                result = self._parse_and_apply_model_metadata(
                    expected_job=stamp,
                    downloaded_gcode_filename=downloaded_gcode_filename,
                    slice_info_bytes=slice_info_bytes,
                    cover_image_bytes=cover_image_bytes,
                    plate_json_bytes=plate_json_bytes,
                    pick_image_bytes=pick_image_bytes,
                )

        except Exception as e:
            LOGGER.error(f"Unexpected error parsing model data: {e}")

        self.prune_print_history_files()

        return result

    # The task list is of the following form with a 'hits' array with typical 20 entries.
    #
    # "total": 531,
    # "hits": [
    #     {
    #     "id": 35237965,
    #     "designId": 0,
    #     "designTitle": "",
    #     "instanceId": 0,
    #     "modelId": "REDACTED",
    #     "title": "REDACTED",
    #     "cover": "REDACTED",
    #     "status": 4,
    #     "feedbackStatus": 0,
    #     "startTime": "2023-12-21T19:02:16Z",
    #     "endTime": "2023-12-21T19:02:35Z",
    #     "weight": 34.62,
    #     "length": 1161,
    #     "costTime": 10346,
    #     "profileId": 35276233,
    #     "plateIndex": 1,
    #     "plateName": "",
    #     "deviceId": "REDACTED",
    #     "amsDetailMapping": [
    #         {
    #         "ams": 4,
    #         "sourceColor": "F4D976FF",
    #         "targetColor": "F4D976FF",
    #         "filamentId": "GFL99",
    #         "filamentType": "PLA",
    #         "targetFilamentType": "",
    #         "weight": 34.62
    #         }
    #     ],
    #     "mode": "cloud_file",
    #     "isPublicProfile": false,
    #     "isPrintable": true,
    #     "deviceModel": Printers.P1P,
    #     "deviceName": "Bambu P1P",
    #     "bedType": "textured_plate"
    #     },

    def _download_task_data_from_cloud(self):
        # Must have an auth token for this to be possible
        if self._client.bambu_cloud.auth_token == "":
            return

        self._apply_cloud_task(self._fetch_cloud_task())

    def _cloud_task_ids(self) -> frozenset[str]:
        """The ids the running job's cloud task can have, empty if the printer reported none."""
        # Newer firmware reports the cloud task's id in both fields, older firmware two different ids.
        return frozenset(
            str(value) for value in (self.task_id, self.subtask_id) if value
        ) - {"0"}

    def _fetch_cloud_task(self) -> dict | None:
        retry = min(self._cloud_task_retries, len(CLOUD_TASK_RETRY_DELAYS) - 1)
        self._next_cloud_task_retry_at = (
            time.monotonic() + CLOUD_TASK_RETRY_DELAYS[retry]
        )
        return self._client.bambu_cloud.get_latest_task_for_printer(
            self._client._serial, self._cloud_task_ids()
        )

    def _is_own_cloud_task(self, task: dict) -> bool:
        return str(task.get("id")) in self._cloud_task_ids()

    def _is_previous_cloud_task(self, task: dict) -> bool:
        """Whether this task can only belong to a job before the one that is running."""
        return (
            self._is_printing()
            and self._print_type != "local"
            and not self._is_own_cloud_task(task)
            and task.get("status") in CLOUD_TASK_ENDED_STATUSES
        )

    def _is_unconfirmed_cloud_task(self, task: dict) -> bool:
        """Whether this task may not be the running job's, as far as the printer's ids can tell."""
        if self._cloud_task_ids():
            return not self._is_own_cloud_task(task)
        return self._is_previous_cloud_task(task)

    def _cloud_task_retry_due(self) -> bool:
        if not self._is_printing() or self._print_type != "cloud":
            return False
        if self._client.bambu_cloud.auth_token == "":
            return False
        if self._model_metadata_loaded or self._ftpThread is not None:
            return False
        if self._cloud_task_retries >= len(CLOUD_TASK_RETRY_DELAYS):
            return False
        if (
            self._next_cloud_task_retry_at is None
            or time.monotonic() < self._next_cloud_task_retry_at
        ):
            return False
        return (
            self._task_data is None
            or not self._task_data.get("weight")
            or self._is_unconfirmed_cloud_task(self._task_data)
        )

    def _retry_cloud_task(self):
        LOGGER.debug("RETRYING CLOUD TASK FOR ACTIVE PRINT")
        self._cloud_task_retries += 1
        task = self._fetch_cloud_task()
        if task is None or self._is_unconfirmed_cloud_task(task):
            return
        # Applying a task downloads its cover, so don't repeat that for one that still has no weight.
        already_applied = self._task_data is not None and self._task_data.get(
            "id"
        ) == task.get("id")
        if already_applied and not task.get("weight"):
            return
        self._apply_cloud_task(task)

    def _apply_cloud_task(self, task: dict | None):
        self._task_data = task
        self._ams_print_weights = {}
        self._ams_print_lengths = {}
        if self._task_data is None:
            LOGGER.debug("No bambu cloud task data found for printer.")
            self._client._device.cover_image.set_image(None)
            self.print_weight = 0
            self.print_length = 0
            self.print_bed_type = "unknown"
            # A failed cloud lookup mid-print (an outage) says nothing about the running job's times.
            if not self._is_printing():
                self.start_time = None
                self.end_time = None
        elif self._is_previous_cloud_task(task):
            LOGGER.debug("Newest bambu cloud task belongs to an earlier print.")
            self.print_weight = 0
            self.print_length = 0
        else:
            LOGGER.debug("Updating bambu cloud task data found for printer.")
            # For local prints with FTP available, the printer's 3mf is the
            # authoritative source. Bambu Cloud's "latest task" can lag behind
            # the active print, and a print started from the printer's own
            # touchscreen registers no cloud task at all, so the newest one can
            # belong to an arbitrarily older job.
            use_cloud_task = not (
                self._print_type == "local" and self._client.ftp_enabled
            )
            url = self._task_data.get("cover", "")
            if use_cloud_task and url != "":
                data = self._client.bambu_cloud.download(url)
                self._client._device.cover_image.set_image(data)

            self.print_bed_type = self._task_data.get("bedType", self.print_bed_type)

            # The cover was already guarded against that staleness. The print
            # figures need the same guard: filament usage attributed to another
            # job, and to that job's trays, is silently wrong rather than
            # visibly missing.
            if use_cloud_task:
                self.print_length = (
                    self._task_data.get("length", self.print_length * 100) / 100
                )
                self.print_weight = self._task_data.get("weight", self.print_weight)
                ams_print_data = self._task_data.get("amsDetailMapping", [])
                if self.print_weight != 0:
                    for ams_data in ams_print_data:
                        index = ams_data["ams"]
                        weight = ams_data["weight"]
                        if ams_slot_name(index) is not None:
                            self._ams_print_weights[index] = weight
                            self._ams_print_lengths[index] = (
                                self.print_length * weight / self.print_weight
                            )
                        else:
                            # Common case is this is a machine without an AMS and we get index == 255 (not 254 as might be expected)
                            # And probably also a machine with an AMS but you did a print from the external spool.
                            # This could also hit if you have reconfigured your printer and removed an AMS.
                            LOGGER.debug(
                                f"AMS tray {index} not found in _ams_print_weights"
                            )
                            LOGGER.debug(f"ams_print_data: {ams_print_data}")

            status = self._task_data["status"]
            LOGGER.debug(f"CLOUD PRINT STATUS: {status}")
            # The same staleness guard as the print figures: for a local FTP print the
            # newest cloud task can be an older job, and its start time would then be
            # counted as usage hours when this print ends.
            if status == 4 and use_cloud_task:
                # If we generate the start time (not X1), then rely more heavily on the cloud task data and
                # do so uniformly so we always have matched start/end times.
                # "startTime": "2023-12-21T19:02:16Z"

                cloud_time_str = self._task_data.get("startTime", "")
                LOGGER.debug(f"CLOUD START TIME1: {self.start_time}")
                if cloud_time_str != "":
                    cloud_dt = parser.parse(cloud_time_str)
                    if cloud_dt.tzinfo is None:
                        cloud_dt = cloud_dt.replace(tzinfo=tz.UTC)
                    # Convert everything to UTC-aware datetime
                    self.start_time = cloud_dt.astimezone(tz.UTC)
                    LOGGER.debug(f"CLOUD START TIME2: {self.start_time}")

                # A running task's "endTime" is a placeholder seconds after its "startTime", not the
                # expected finish, so the end time stays the one worked out from mc_remaining_time.
                # Taking it here sent the end time back to the start time on every refresh (#2388).

    def _identify_objects_in_pick_image(self, image: Image) -> set:
        LOGGER.debug("Processing the pick image for objects")
        # Open the pick image so we can detect objects present
        image_width, image_height = image.size

        seen_colors = set()
        seen_identify_ids = set()

        # Loop through every pixel and label the first occurrence of each unique color
        pixels = image.load()
        for y in range(image_height):
            for x in range(image_width):
                current_color = pixels[x, y]
                r, g, b, a = current_color

                # Skip this pixel if it's transparent or already identified
                if a == 0 or current_color in seen_colors:
                    continue

                # Convert the colour to the decimal representation of its hex value
                identify_id = int(f"0x{b:02X}{g:02X}{r:02X}", 16)
                seen_colors.add(current_color)
                seen_identify_ids.add(str(identify_id))

        object_count = len(seen_identify_ids)
        LOGGER.debug(
            f"Finished proccessing pick image, found {object_count} object{'s'[: object_count ^ 1]}"
        )
        return seen_identify_ids

    async def async_ftp_file_check(self, file_path: str, expected_size: int) -> bool:
        """Async check if a file exists on the printer via FTP and matches the expected size."""
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(
            None, self._sync_ftp_check, file_path, expected_size
        )

    def _sync_ftp_check(self, file_path: str, expected_size: int) -> bool:
        """Synchronous FTP check method to run in executor."""
        ftp = None
        try:
            # Use the connection helper from bambu_client
            ftp = self._client.ftp_connection()

            LOGGER.debug(f"FTP file check: Getting file size for {file_path}")
            # Get file size
            size = ftp.size(file_path)
            LOGGER.debug(
                f"FTP file check: File size is {size}, expected {expected_size}"
            )

            return int(size) == expected_size

        except Exception as e:
            LOGGER.debug(f"FTP file check failed for {file_path}: {e}")
            return False
        finally:
            if ftp:
                try:
                    ftp.quit()
                except Exception:
                    pass

    async def async_ftp_upload_file(
        self, local_path: str, remote_path: str, progress_callback=None
    ) -> bool:
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(
            None, self._sync_ftp_upload, local_path, remote_path, progress_callback
        )

    def _sync_ftp_upload(
        self, local_path: str, remote_path: str, progress_callback=None
    ) -> bool:
        try:
            # Before we upload, make sure the file is present in this printer's local cache directory
            relative_path = remote_path.lstrip("/")
            this_printer_cache_file_path = (
                Path(self._client.cache_path) / "prints" / relative_path
            )
            this_printer_cache_file_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(local_path, this_printer_cache_file_path)
            LOGGER.debug(f"Copied file to local cache: {this_printer_cache_file_path}")
        except Exception as e:
            LOGGER.error(f"Failed to copy file to local cache: {e}")

        ftp = None
        try:
            ftp = self._client.ftp_connection()

            # Ensure remote directory exists
            dirs = remote_path.strip("/").split("/")[:-1]
            current = ""
            for d in dirs:
                current += f"/{d}"
                try:
                    ftp.mkd(current)
                except Exception:
                    pass  # Directory may already exist which is fine

            LOGGER.debug("FTP upload: Starting file upload")
            file_size = os.path.getsize(local_path)
            filename = os.path.basename(local_path)
            total_sent = 0
            chunk_size = 8192

            def internal_progress_callback(data):
                nonlocal total_sent
                total_sent += len(data)
                if progress_callback:
                    progress_callback(
                        {
                            "serial": self._client._serial,
                            "filename": filename,
                            "bytes_sent": total_sent,
                            "total": file_size,
                        }
                    )

            with open(local_path, "rb") as f:
                try:
                    ftp.storbinary_no_unwrap(
                        f"STOR {remote_path}",
                        f,
                        blocksize=chunk_size,
                        callback=internal_progress_callback,
                    )
                except Exception as e:
                    # Handle the benign 426 “Failure reading network stream” case
                    if "426" in str(e):
                        LOGGER.warning(
                            f"Ignoring benign FTP 426 for {remote_path}: {e}"
                        )
                    else:
                        raise

            # Verify upload really succeeded by comparing file size
            remote_size = ftp.size(remote_path)
            if remote_size != file_size:
                LOGGER.error(
                    f"Size mismatch after FTP upload ({remote_size} != expected {file_size})"
                )
                raise ValueError(
                    f"FTP upload verification failed: remote={remote_size}, local={file_size}"
                )

            LOGGER.debug("FTP upload: Upload completed successfully")

            return True

        except Exception as e:
            LOGGER.debug(f"FTP upload failed for {local_path} to {remote_path}: {e}")
            return False
        finally:
            if ftp:
                try:
                    ftp.quit()
                except Exception:
                    pass


@dataclass
class Info:
    """Return all device related content"""

    # Device state
    serial: str
    device_type: str
    wifi_signal: int
    wifi_sent: datetime
    hw_ver: str
    sw_ver: str
    online: bool
    new_version_state: int
    mqtt_mode: str
    nozzle_diameters: dict[int, float | None]
    nozzle_types: dict[int, str | None]
    usage_hours: float
    hw_switch_state: int
    door_open: bool
    top_cover_open: bool
    airduct_mode: int
    name: str | None

    _ip_address: str
    _force_ip: bool

    def __init__(self, client):
        self._client = client

        self.serial = self._client._serial
        self.name = (
            None  # Unknown until the printer is renamed, no other payload carries it.
        )
        self.device_type = self._client._device_type
        self.wifi_signal = 0
        self.wifi_sent = datetime.now()
        self.hw_ver = "unknown"
        self.sw_ver = "unknown"
        self.online = False
        self.new_version_state = 0
        self.mqtt_mode = "local" if self._client._local_mqtt else "bambu_cloud"
        self.nozzle_diameters = {0: None, 1: None, 15: None}
        self.nozzle_types = {0: None, 1: None, 15: None}
        self.usage_hours = client._usage_hours
        self.hw_switch_state = 0
        self.door_open = False
        self.top_cover_open = False
        self.airduct_mode = 0
        self.airduct_modes_available = []
        self._ip_address = client.host
        self._force_ip = client.settings.get("force_ip", False)

    @property
    def is_hybrid_mode_blocking(self) -> bool:
        if not self.mqtt_mode == "local":
            return False
        if not self._client._device.supports_feature(
            Features.HYBRID_MODE_BLOCKS_CONTROL
        ):
            return False
        return self._client.bambu_cloud.bambu_connected

    def set_online(self, online):
        if self.online != online:
            self.online = online
            if not online:
                self._client._device.hotend_rack.invalidate_control_state()
            self._client.callback("event_printer_data_update")

    def info_update(self, data):

        # Example payload:
        # {
        # "info": {
        #     "command": "get_version",
        #     "sequence_id": "20004",
        #     "module": [
        #     {
        #         "name": "ota",
        #         "project_name": "C11",
        #         "sw_ver": "01.02.03.00",
        #         "hw_ver": "OTA",
        #         "sn": "..."
        #     },
        #     {
        #         "name": "esp32",
        #         "project_name": "C11",
        #         "sw_ver": "00.03.12.31",
        #         "hw_ver": "AP04",
        #         "sn": "..."
        #     },
        modules = data.get("module", [])
        old_device_type = self.device_type
        self.device_type = get_printer_type(modules, self.device_type)
        if old_device_type != self.device_type:
            LOGGER.debug(f"Device is {self.device_type}")
        self.hw_ver = get_hw_version(modules, self.hw_ver)
        self.sw_ver = get_sw_version(modules, self.sw_ver)
        self._client.callback("event_printer_info_update")

    def name_update(self, data):
        # Sent by the printer when it is renamed, e.g. in Bambu Studio or Bambu Handy.
        #
        # Example payload:
        # {
        #     "update": {
        #         "name": "My P1S",
        #         "reason": "success",
        #         "result": "success",
        #         "sequence_id": "0"
        #     }
        # }
        if not isinstance(data, dict) or str(data.get("result")).lower() != "success":
            return
        name = data.get("name")
        if not isinstance(name, str) or name.strip() == "":
            return
        self.name = name
        self._client.callback("event_printer_name_update")

    def print_update(self, data) -> bool:
        old_data = f"{self.__dict__}"

        # Example payload:
        # {
        #     "print": {
        #         "gcode_start_time": "1681479206",
        #         "gcode_state": "IDLE",
        #         "mc_print_stage": "1",
        #         "mc_percent": 100,
        #         "mc_remaining_time": 0,
        #         "wifi_signal": "-53dBm",
        #         "print_type": "idle",
        #         "ipcam": {
        #             "ipcam_dev": "1",
        #             "ipcam_record": "enable"
        #             "resolution": "1080p",        # X1 only
        #             "timelapse": "disable"
        #         },
        #         "layer_num": 0,
        #         "total_layer_num": 0,

        # "print": {
        #   "net": {
        #     "conf": 16,
        #     "info": [
        #       {
        #         "ip": 1594493450,
        #         "mask": 16777215
        #       },
        #       {
        #         "ip": 0,
        #         "mask": 0
        #       }
        #     ]
        #   },

        if not self._force_ip:
            info = (data.get("net") or {}).get("info", [])
            for net in info:
                ip_int = net.get("ip", 0)
                if ip_int != 0:
                    prev_ip_address = self._ip_address
                    self._ip_address = get_ip_address_from_int(ip_int)
                    if self._ip_address != prev_ip_address:
                        # IP address was retrieved from the initial mqtt payload or has changed.
                        self._client.stop_camera()
                        self._client.start_camera()
                    break

        # Version data is provided differently for X1 and P1
        # P1P example:
        # "upgrade_state": {
        #   "sequence_id": 0,
        #   "progress": "",
        #   "status": "",
        #   "consistency_request": false,
        #   "dis_state": 1,
        #   "err_code": 0,
        #   "force_upgrade": false,
        #   "message": "",
        #   "module": "",
        #   "new_version_state": 1,
        #   "new_ver_list": [
        #     {
        #       "name": "ota",
        #       "cur_ver": "01.02.03.00",
        #       "new_ver": "01.03.00.00"
        #     },
        #     {
        #       "name": "ams/0",
        #       "cur_ver": "00.00.05.96",
        #       "new_ver": "00.00.06.32"
        #     }
        #   ]
        # },
        # X1 example:
        # "upgrade_state": {
        #     "ahb_new_version_number": "",
        #     "ams_new_version_number": "",
        #     "consistency_request": false,
        #     "dis_state": 0,
        #     "err_code": 0,
        #     "force_upgrade": false,
        #     "message": "",
        #     "module": "null",
        #     "new_version_state": 2,
        #     "ota_new_version_number": "",
        #     "progress": "0",
        #     "sequence_id": 0,
        #     "status": "IDLE"
        # },
        # The 'new_version_state' value is common to indicate a new upgrade is available.
        # Observed values so far are:
        # 1 - upgrade available
        # 2 - no upgrades available
        # And the P1P lists it's versions in new_ver_list as a structured set of data with old
        # and new versions provided for each component. While the X1 lists only the new version
        # in separate string properties.

        self.new_version_state = (data.get("upgrade_state") or {}).get(
            "new_version_state", self.new_version_state
        )

        # Nozzle data is provided differently for dual-nozzle printers (at least)
        # New (H2D):
        #  "nozzle": {
        #    "info": [
        #      {"id": 0, "diameter": "0.4", "type": "HS01"},
        #      {"id": 1, "diameter": "0.4", "type": "HS01"}
        #    ]
        # },
        # Old (X1C v1.08.02.00 firmware):
        #  "nozzle": {
        #    "0": {
        #      "info": 8,
        #      "temp": 23
        #    },
        #    "info": 69
        #  }
        # Old:
        #   "nozzle_diameter": "0.4",
        #   "nozzle_type": "hardened_steel",
        nozzle_data = data.get("device", {}).get("nozzle", {}).get("info")
        if nozzle_data is not None and isinstance(nozzle_data, list):
            for entry in nozzle_data:
                if entry.get("id") in (0, 1):
                    self.nozzle_diameters[entry["id"]] = float(entry.get("diameter", 0))
                    self.nozzle_types[entry["id"]] = Info._nozzle_type_name(
                        entry.get("type", "")
                    )
        else:
            if "nozzle_diameter" in data:
                self.nozzle_diameters[0] = float(data["nozzle_diameter"])
            if "nozzle_type" in data:
                self.nozzle_types[0] = data["nozzle_type"]

        # Door status may be provided in two places depending on printer model.
        # X1 example:
        #   "home_flag": -1066934785,   # closed
        #   "home_flag": -1058546177,   # open
        # H2 example:
        #   "stat": "46258008",  # closed
        #   "stat": "46A58008",  # open
        if self.device_type in [Printers.X1, Printers.X1C, Printers.X1E]:
            if "home_flag" in data:
                self.door_open = (data["home_flag"] & Home_Flag_Values.DOOR_OPEN) != 0
        elif "stat" in data:
            stat_value = int(data["stat"], 16)
            self.door_open = (stat_value & Stat_Flag_Values.DOOR_OPEN) != 0
            # H2 series top glass cover, e.g. H2C:
            #   "stat": "640258000",  # closed
            #   "stat": "641258000",  # open
            self.top_cover_open = (stat_value & Stat_Flag_Values.TOP_COVER_OPEN) != 0

        # Airduct mode is provided under print/device/airduct
        airduct_data = data.get("device", {}).get("airduct", {})
        self.airduct_mode = airduct_data.get("modeCur", self.airduct_mode)

        mode_list = airduct_data.get("modeList")
        if mode_list is not None:
            self.airduct_modes_available = [
                AIRDUCT_MODES[entry["modeId"]]
                for entry in mode_list
                if entry.get("modeId") in AIRDUCT_MODES
            ]

        # Bit 0 is the right (or only) extruder, bit 1 the left.
        self.hw_switch_state = data.get("hw_switch_state", self.hw_switch_state)

        # Compute if there's a delta before we check the wifi_signal value.
        changed = old_data != f"{self.__dict__}"

        # Now test the wifi signal to minimize how frequently we sent data upates to home assistant. We want
        # these changes to be done outside the delta test above so that we don't trigger an update every 2-3s
        # due the noise in this value on A1/P1 printers.
        old_wifi_signal = self.wifi_signal
        self.wifi_signal = int(
            data.get("wifi_signal", str(self.wifi_signal)).replace("dBm", "")
        )
        if self.wifi_signal != old_wifi_signal:
            if (datetime.now() - self.wifi_sent) > timedelta(seconds=60):
                # It's been long enough. We can send this one.
                self.wifi_sent = datetime.now()
                changed = True

        return changed

    @property
    def extruder_filament_state(self) -> bool:
        return self.hw_switch_state != 0

    @property
    def left_extruder_filament_state(self) -> bool:
        return bool(self.hw_switch_state & 0x2)

    @property
    def right_extruder_filament_state(self) -> bool:
        return bool(self.hw_switch_state & 0x1)

    @property
    def active_nozzle_diameter(self) -> float | None:
        return self.nozzle_diameters[self._client._device.extruder.active_nozzle_index]

    @property
    def active_nozzle_type(self) -> str | None:
        return self.nozzle_types[self._client._device.extruder.active_nozzle_index]

    @property
    def left_nozzle_diameter(self) -> float | None:
        return self.nozzle_diameters[1]

    @property
    def left_nozzle_type(self) -> str | None:
        return self.nozzle_types[1]

    @property
    def right_nozzle_diameter(self) -> float | None:
        return self.nozzle_diameters[0]

    @property
    def right_nozzle_type(self) -> str | None:
        return self.nozzle_types[0]

    @property
    def is_local_mqtt(self):
        return self._client._local_mqtt

    @property
    def has_bambu_cloud_connection(self) -> bool:
        return self._client.bambu_cloud.auth_token != ""

    @property
    def ip_address(self) -> str:
        return self._ip_address

    def set_prompt_sound(self, enable: bool):
        if enable:
            self._client.publish(PROMPT_SOUND_ENABLE)
        else:
            self._client.publish(PROMPT_SOUND_DISABLE)

    def set_airduct_mode(self, option: str):
        mode_id = next((k for k, v in AIRDUCT_MODES.items() if v == option), 0)
        command = AIRDUCT_SET_MODE_TEMPLATE.copy()
        command["print"] = {**command["print"], "modeId": mode_id}
        self._client.publish(command)

    def buzzer_silence(self):
        self._client.publish(BUZZER_SET_SILENT)

    def buzzer_fire_alarm(self):
        self._client.publish(BUZZER_SET_ALARM)

    def buzzer_attention_beep(self):
        self._client.publish(
            BUZZER_SET_SILENT
        )  # need to reset first for it to work properly
        self._client.publish(BUZZER_SET_BEEPING)

    @staticmethod
    def _nozzle_type_name(nozzle_type_code: str) -> str:
        if nozzle_type_code == "":
            return "unknown"

        # Second character indicates flow type (TPU high flow, high flow, standard)
        # There is only one TPU High-Flow nozzle offered as of this writing, and
        # Bambu Lab does not characterize the material.
        if nozzle_type_code[1] == "U":
            return "tpu_high_flow"

        if nozzle_type_code[1] in ("H", "E"):
            flow_prefix = "high_flow_"
        else:
            flow_prefix = ""

        # Last two digits indicate the material
        material_code = nozzle_type_code[2:4]
        _MATERIALS = {
            "00": "stainless_steel",
            "01": "hardened_steel",
            "05": "tungsten_carbide",
        }
        return flow_prefix + _MATERIALS.get(material_code, "unknown")


class Hotend:
    """Represents a single hotend in the Hotend Rack."""

    def __init__(self, hotend_id: int):
        self.id = hotend_id
        self.diameter: float = 0.0
        self.type_code: str = ""
        self.type_name: str = "unknown"
        self.serial: str = ""
        self.tm: int = 0
        # Total nozzle printing time in seconds (the printer's ``p_t`` field).
        self.print_time: int = 0
        self.wear: int = 0
        self.stat: int = 0
        self.color_m: str = "00000000"
        self.fila_id: str = ""
        self._active: bool = False
        self.temperature: int | None = None
        self.target_temperature: int | None = None
        self.filament_source: int | None = None

    @property
    def active(self) -> bool:
        return self._active

    @active.setter
    def active(self, value: bool):
        self._active = value

    @property
    def flow_type(self) -> str:
        if not self.type_code or len(self.type_code) < 2:
            return "Unknown"
        return "High Flow" if self.type_code[1] == "H" else "Standard"

    @property
    def status_name(self) -> str:
        status_bits = (self.stat >> 1) & 0x3
        return {0: "normal", 1: "abnormal", 2: "unknown"}.get(status_bits, "unknown")

    def print_update(self, data: dict) -> bool:
        old_data = f"{self.__dict__}"
        self.diameter = data.get("diameter", self.diameter)
        type_code = data.get("type", self.type_code)
        if type_code != self.type_code:
            self.type_code = type_code
            self.type_name = (
                Info._nozzle_type_name(type_code) if type_code else "unknown"
            )
        self.serial = data.get("sn", self.serial)
        self.tm = data.get("tm", self.tm)
        self.print_time = data.get("p_t", self.print_time)
        self.wear = data.get("wear", self.wear)
        self.stat = data.get("stat", self.stat)
        self.color_m = data.get("color_m", self.color_m)
        self.fila_id = data.get("fila_id", self.fila_id)
        source = data.get("snow")
        if isinstance(source, int) and not isinstance(source, bool):
            self.filament_source = source
        packed_temp = data.get("temp")
        if isinstance(packed_temp, int) and not isinstance(packed_temp, bool):
            self.temperature = packed_temp & 0xFFFF
            self.target_temperature = (packed_temp >> 16) & 0xFFFF
        return old_data != f"{self.__dict__}"


class HotendRack:
    """Manages the Hotend Rack (Vortek tool changer) system."""

    RACK_SLOT_IDS = range(16, 22)  # IDs 16-21

    def __init__(self, client):
        self._client = client
        self.hotends: dict[int, Hotend] = {}
        self.exist_bitmask: int = 0
        self.state: int = 0
        self.src_id: int = 0
        self.tar_id: int = 0
        self.holder_pos: int = 0
        self.holder_stat: int = 0
        self.mounted_slot_id: int | None = None
        self._holder_job = None
        self._holder_stat_known = False
        self._print_state_known = False
        self._move_pending_at = None
        self._move_seen_busy = False
        self._move_lock = threading.RLock()

    def invalidate_control_state(self):
        """Require fresh printer and holder status after a disconnect."""
        with self._move_lock:
            self._holder_job = None
            self._holder_stat_known = False
            self._print_state_known = False
            self._move_pending_at = None
            self._move_seen_busy = False

    @property
    def can_move(self) -> bool:
        """Only permit Swaptek rack movement when the reported state is safe."""
        with self._move_lock:
            device = self._client._device
            return bool(
                self.is_swaptek
                and device.has_full_printer_data
                and device.info.online
                and device.supports_feature(Features.HOTEND_RACK)
                and not device.print_fun.mqtt_signature_required
                and self._print_state_known
                and device.print_job.gcode_state in ("IDLE", "FINISH", "FAILED")
                and self._holder_stat_known
                and self.holder_stat == 0
                and self._holder_job == 0
                and self._move_pending_at is None
            )

    def move(self, direction: str) -> bool:
        """Publish a Swaptek rack movement request, not an assumed result."""
        action = {"up": 1, "down": 2}.get(direction)
        with self._move_lock:
            if action is None or not self.can_move:
                return False
            self._move_pending_at = time.monotonic()
            self._move_seen_busy = False
            try:
                published = self._client.publish(
                    {
                        "print": {
                            "command": "nozzle_holder_ctrl",
                            "sequence_id": "0",
                            "action": action,
                        }
                    }
                )
            except Exception:
                self._move_pending_at = None
                raise
            if not published:
                self._move_pending_at = None
            return bool(published)

    def _update_holder(self, data) -> bool:
        """Track holder-only reports and confirm completed movement."""
        changed = False
        with self._move_lock:
            if isinstance(data.get("gcode_state"), str) and not self._print_state_known:
                self._print_state_known = True
                changed = True
            device = data.get("device")
            holder = device.get("holder") if isinstance(device, dict) else None
            if not isinstance(holder, dict):
                return changed
            for attr, key in (
                ("holder_pos", "pos"),
                ("holder_stat", "stat"),
                ("_holder_job", "job"),
            ):
                value = holder.get(key)
                if type(value) is int and value >= 0:
                    if value != getattr(self, attr):
                        setattr(self, attr, value)
                        changed = True
                    if key == "stat" and not self._holder_stat_known:
                        self._holder_stat_known = True
                        changed = True
                elif key in holder and key in ("stat", "job"):
                    if key == "stat" and self._holder_stat_known:
                        self._holder_stat_known = False
                        changed = True
                    elif key == "job" and self._holder_job is not None:
                        self._holder_job = None
                        changed = True
            if self._move_pending_at is not None:
                # Status reports can be partial. Do not combine a post-move idle
                # value with a cached pre-move value to declare the move complete.
                if (self._holder_stat_known and self.holder_stat != 0) or (
                    self._holder_job is not None and self._holder_job != 0
                ):
                    self._move_seen_busy = True
                elif (
                    type(holder.get("stat")) is int
                    and holder["stat"] == 0
                    and type(holder.get("job")) is int
                    and holder["job"] == 0
                    and (
                        self._move_seen_busy
                        or time.monotonic() - self._move_pending_at >= 30
                    )
                ):
                    self._move_pending_at = None
                    self._move_seen_busy = False
                    changed = True
        return changed

    @property
    def is_swaptek(self) -> bool:
        return self.tool_count is not None

    @property
    def tool_count(self) -> int | None:
        """How many PrintTools the printer's Swaptek rack holds, or None without one."""
        return SWAPTEK_TOOL_COUNT.get(self._client._device.info.device_type)

    def linked_filament(self, slot_id: int):
        """Return the nonempty spool explicitly linked by the printer."""
        tool = self.hotends.get(slot_id)
        if tool is None or tool.filament_source is None:
            return None
        ams_id, tray_id = tool.filament_source >> 8, tool.filament_source & 0xFF
        unit = self._client._device.ams.data.get(ams_id)
        if unit is None or not 0 <= tray_id < len(unit.tray):
            return None
        tray = unit.tray[tray_id]
        return None if tray.empty else tray

    def filament_diameter(self, slot_id: int) -> float | None:
        """Reported spool diameter; never infer it from nozzle/tool type."""
        tray = self.linked_filament(slot_id)
        return tray.filament_diameter if tray is not None else None

    def filament_attributes(self, slot_id: int) -> dict:
        tray = self.linked_filament(slot_id)
        source = self.hotends[slot_id].filament_source
        return {
            "filament_diameter": tray.filament_diameter if tray is not None else None,
            "filament_name": tray.name if tray is not None else None,
            "filament_type": tray.type if tray is not None else None,
            "remaining_weight_g": tray.remaining_weight_g if tray is not None else None,
            "remaining_percent": tray.remain
            if tray is not None and tray.remain >= 0
            else None,
            "ams_id": source >> 8 if tray is not None else None,
            "ams_slot": (source & 0xFF) + 1 if tray is not None else None,
        }

    def is_slot_occupied(self, slot_id: int) -> bool:
        """Check if a rack slot physically has a hotend."""
        return bool(self.exist_bitmask & (1 << slot_id))

    def _is_vortek_system(self, exist_bitmask: int, nozzle_info: list | None) -> bool:
        """Check if any hotend ID >= 16 exists in the bitmask or info array."""
        if exist_bitmask >= (1 << 16):
            return True
        if nozzle_info is not None and isinstance(nozzle_info, list):
            return any(entry.get("id", 0) >= 16 for entry in nozzle_info)
        return False

    def print_update(self, data) -> bool:
        changed = self._update_holder(data)

        nozzle_data = data.get("device", {}).get("nozzle", {})
        if not nozzle_data:
            return changed

        exist = nozzle_data.get("exist", self.exist_bitmask)
        nozzle_info = nozzle_data.get("info")

        if not self._is_vortek_system(exist, nozzle_info):
            return changed

        if self.exist_bitmask != exist:
            self.exist_bitmask = exist
            changed = True

        for attr, key in [
            ("state", "state"),
            ("src_id", "src_id"),
            ("tar_id", "tar_id"),
        ]:
            value = nozzle_data.get(key)
            if value is not None and value != getattr(self, attr):
                setattr(self, attr, value)
                changed = True

        # Initialize rack slots that don't exist yet
        tool_count = self.tool_count
        for slot_id in range(16, 16 + tool_count) if tool_count else self.RACK_SLOT_IDS:
            if slot_id not in self.hotends:
                self.hotends[slot_id] = Hotend(slot_id)

        # Update hotend data from info array
        if nozzle_info is not None and isinstance(nozzle_info, list):
            for entry in nozzle_info:
                nid = entry.get("id")
                if self.is_swaptek:
                    # addr_id identifies the PrintTool even while its live id is 0
                    # on the carriage. Parked ids are 16 + addr_id.
                    address = entry.get("addr_id")
                    if isinstance(address, int) and 0 <= address < tool_count:
                        slot_id = 16 + address
                        if isinstance(nid, int) and nid < 16:
                            if self.mounted_slot_id != slot_id:
                                self.mounted_slot_id = slot_id
                                changed = True
                        elif nid == slot_id and self.mounted_slot_id == slot_id:
                            # Delta updates may report only the returned tool.
                            self.mounted_slot_id = None
                            changed = True
                        normalized = dict(entry, id=slot_id)
                        if self.hotends[slot_id].print_update(normalized):
                            changed = True
                    continue
                if nid is not None and nid in self.hotends:
                    # Rack slot data (IDs 16-21)
                    if self.hotends[nid].print_update(entry):
                        changed = True
                elif (
                    nid is not None
                    and nid < 16
                    and entry.get("type")
                    and entry.get("sn", "N/A") != "N/A"
                    and self.tar_id in self.hotends
                ):
                    # Extruder nozzle with valid serial — update the mounted hotend's rack slot
                    if self.hotends[self.tar_id].print_update(entry):
                        changed = True

        if self.is_swaptek:
            for slot_id, hotend in self.hotends.items():
                active = slot_id == self.mounted_slot_id
                if hotend.active != active:
                    hotend.active = active
                    changed = True

        return changed


# The AMS occasionally reports a single wildly wrong temperature/humidity sample
# (e.g. 28 C -> 88 C -> 28 C), which shows up as spikes in history (#2134). A jump
# larger than this is held back until the next reading confirms it.
AMS_READING_SPIKE_THRESHOLDS = {
    "temperature": 5.0,  # degrees C between consecutive readings
    "humidity": 5,  # percentage points between consecutive readings
}


@dataclass
class AMSInstance:
    """Return all AMS instance related info"""

    model: str
    tray: list[AMSTray]
    zones: dict[int, dict] = field(default_factory=dict)
    # The rack AMS model in the unit's status, which can arrive before its version module
    reported_model: str | None = None
    # The AMS type in the unit's status (low 4 bits of `info`), None until reported
    ams_type: int | None = None
    # The unit's `dry_sf_reason` codes; a rack AMS reports them per zone instead
    dry_sf_reason: list | None = None

    _active: bool = False
    serial: str = ""
    sw_version: str = ""
    hw_version: str = ""
    index: int = 0
    humidity_index: int = 0
    humidity: int = 0
    temperature: int = 0
    remaining_drying_time: int = 0
    drying_temperature: int = 0
    drying_duration: int = 0
    drying_filament: str = ""
    connected_nozzle: str | None = None
    status: str = "idle"
    _accepted_readings: dict = field(default_factory=dict, repr=False)
    _unconfirmed_readings: dict = field(default_factory=dict, repr=False)

    def __init__(self, client, model, index):
        self.model = model
        self.index = index
        self.zones = {}
        self._accepted_readings = {}
        self._unconfirmed_readings = {}
        if model in RACK_AMS_SLOT_COUNT:
            self.tray = [AMSTray(client) for _ in range(RACK_AMS_SLOT_COUNT[model])]
        elif index >= 128:
            self.tray = [None]
            self.tray[0] = AMSTray(client)
        else:
            self.tray = [None] * 4
            self.tray[0] = AMSTray(client)
            self.tray[1] = AMSTray(client)
            self.tray[2] = AMSTray(client)
            self.tray[3] = AMSTray(client)

    def set_slot_count(self, client, count: int) -> None:
        """Match the trays to the unit's slots, keeping those already there."""
        missing = max(count - len(self.tray), 0)
        self.tray = self.tray[:count] + [AMSTray(client) for _ in range(missing)]

    def accept_reading(self, attribute: str, value) -> bool:
        """Return whether a sensor reading should be applied, rejecting one-off spikes.

        A reading close to the last accepted one is applied immediately. A large jump is
        held back and only applied when the following reading lands close to it, so a
        genuine step change is delayed by one message while a single glitch is dropped.
        """
        threshold = AMS_READING_SPIKE_THRESHOLDS.get(attribute)
        if threshold is None:
            return True
        last = self._accepted_readings.get(attribute)
        unconfirmed = self._unconfirmed_readings.pop(attribute, None)
        is_plausible = (
            last is None
            or abs(value - last) <= threshold
            or (unconfirmed is not None and abs(value - unconfirmed) <= threshold)
        )
        if not is_plausible:
            LOGGER.debug(
                "Holding AMS %s %s reading %s (last accepted %s) until confirmed",
                self.index,
                attribute,
                value,
                last,
            )
            self._unconfirmed_readings[attribute] = value
            return False
        self._accepted_readings[attribute] = value
        return True

    @property
    def device_name_suffix(self) -> str:
        """Use the model name for a rack AMS instead of treating its bus ID as a count."""
        if self.model in RACK_AMS_SLOT_COUNT:
            return self.model.replace(" ", "_")
        return f"AMS_{self.index + 1 if self.index < 128 else self.index}"

    @property
    def active(self):
        return self._active

    @property
    def drying_time(self) -> int | None:
        """Return the remaining drying time in minutes."""
        if self.model != "AMS 3H":
            return self.remaining_drying_time

        # Observed H3C reports put drying settings in zone 0 and repeat the timer in zone 1.
        value = self.zones.get(0, {}).get("dry_time")
        return value if type(value) is int and value >= 0 else None

    @property
    def is_drying(self) -> bool | None:
        """Report AMS-wide drying activity from the available timer."""
        remaining = self.drying_time
        return remaining > 0 if remaining is not None else None

    @property
    def drying_zone(self) -> dict | None:
        """A rack AMS zone that can dry: Bambu Studio counts a zone holding two slots."""
        for zone_id in sorted(self.zones):
            slots = self.zones[zone_id].get("zone_slots")
            if isinstance(slots, list) and len(slots) == 2:
                return self.zones[zone_id]
        return None

    @property
    def can_dry(self) -> bool:
        """Whether this AMS can dry filament, from what the unit reports (not its name).

        As in Bambu Studio: the AMS 2 Pro and AMS HT types always can, and a rack AMS can
        when it reports a drying zone. Before the unit has reported its type, fall back to
        the known drying models.
        """
        if self.ams_type is None:
            return self.model in AMS_DRYING_MODELS
        if self.ams_type in AMS_DRYING_TYPES:
            return True
        if self.zones:
            return self.drying_zone is not None
        # A rack AMS whose zones haven't been reported yet
        return self.ams_type in RACK_AMS_DRYING_TYPES

    @property
    def max_drying_temperature(self) -> int:
        """The highest drying temperature in °C: 65 on the AMS 2 Pro, 85 on the others."""
        if self.ams_type == AMS_2_PRO_TYPE or (
            self.ams_type is None and self.model == "AMS 2 Pro"
        ):
            return AMS_2_PRO_MAX_DRYING_TEMPERATURE
        return AMS_MAX_DRYING_TEMPERATURE

    @property
    def drying_blocked_reasons(self) -> list[str] | None:
        """Why the AMS can't start drying now; empty when it can, None if not reported."""
        zone = self.drying_zone
        codes = zone.get("dry_sf_reason") if zone is not None else self.dry_sf_reason
        if not isinstance(codes, list):
            return None
        return [
            AMS_DRYING_BLOCKED_REASONS.get(code, "unknown")
            for code in codes
            if type(code) is int
        ]


# The H3C reports a 2.85 mm spool in AMS 3H slot k as virtual slot 255 - k instead of as
# AMS tray k. Bambu Studio maps the P3C's virtual slots onto its PrintTools the same way. Ids 255
# and 254 stay with the external spools, as on every other printer.
RACK_AMS_VIRTUAL_SLOT_IDS = range(247, 254)
# Tray state used when a loaded vir_slot entry carries no `state` field of its own. Without it,
# the tray keeps the state the AMS reported for it (no spool), which would hide the spool.
RACK_AMS_VIRTUAL_SLOT_LOADED_STATE = (
    AMSTrayStateFlags.SPOOL | AMSTrayStateFlags.METADATA | AMSTrayStateFlags.STEADY
)


def extruder_slot(value: int) -> tuple[int, int]:
    """Split an extruder `snow`/`star` value (unit << 8 | tray) into (ams index, tray index)."""
    if value == 0xFF:
        # Sent instead of 0xFFFF for "no tray" (the X1C does so when idle), like the legacy
        # tray_now/tray_tar. Splitting it would give AMS 0.
        return 255, 255
    return value >> 8, value & 0xFF


def _virtual_slot_has_metadata(entry: dict) -> bool:
    """True when a vir_slot entry carries filament metadata for a mounted spool."""
    tray_type = entry.get("tray_type")
    return bool(entry.get("tray_info_idx")) or bool(tray_type and tray_type != "Empty")


def _virtual_slot_loaded(entry: dict) -> bool:
    """True when a vir_slot entry reports a mounted spool."""
    if "state" in entry:
        try:
            state = int(entry["state"])
        except TypeError, ValueError:
            return False
        if ams_tray_spool_loaded(state):
            return True
        # H3C firmware can report a mounted 2.85 mm bypass spool with state 257
        # (0x101: SPOOL set, no MOTION, STEADY absent) alongside filament metadata (#2535).
        return (
            bool(state & AMSTrayStateFlags.SPOOL)
            and not (state & AMSTrayStateFlags.MOTION)
            and _virtual_slot_has_metadata(entry)
        )
    return _virtual_slot_has_metadata(entry)


def _parse_ams_info(value) -> int | None:
    """The `info` bits of an AMS status entry, sent as a hex string or a number."""
    if value is None:
        return None
    try:
        return int(value, 16) if isinstance(value, str) else int(value)
    except TypeError, ValueError, OverflowError:
        LOGGER.debug("Ignoring invalid AMS info: %r", value)
        return None


@dataclass
class AMSList:
    """Return all AMS related info"""

    data: dict[int, AMSInstance]

    _nozzle_tray_index: dict
    _nozzle_ams_index: dict
    _nozzle_target_ams_index: dict
    _nozzle_has_filament: dict
    _extruder_info_reported: bool = False
    _ams_status: int = 0
    _first_initialization_done: bool = False

    def __init__(self, client):
        self._client = client
        self._nozzle_tray_index = {0: 0, 1: 0, 15: 0}
        self._nozzle_ams_index = {0: 0, 1: 0, 15: 0}
        self._nozzle_target_ams_index = {0: 255, 1: 255, 15: 255}
        # Filament sensor state of each extruder (0 = right or only, 1 = left).
        self._nozzle_has_filament = {0: False, 1: False}
        self._extruder_info_reported = False
        self.data = {}
        # Latest vir_slot payload per rack AMS virtual slot id.
        self._virtual_slots: dict[int, dict] = {}
        # Last per-tray `state` the AMS itself reported, keyed by (ams index, tray index).
        self._reported_tray_states: dict[tuple[int, int], int] = {}
        # Rack AMS tray indices currently showing virtual slot filament.
        self._virtual_overlaid_trays: frozenset[int] = frozenset()

    def _rack_ams_index(self) -> int | None:
        return next(
            (
                index
                for index, ams in self.data.items()
                if ams.model in RACK_AMS_SLOT_COUNT
            ),
            None,
        )

    def _rack_ams_module_index(self, module: dict, model: str) -> int | None:
        """Resolve the unit id a rack AMS version module belongs to.

        Some firmware (e.g. H3C 01.00.02.00) reports the module as a bare "n10a" with no id
        (#2305), so fall back to the unit the status reports as that model. Until it does, the
        module is skipped; the version is requested again once the unit shows up.
        """
        _, _, suffix = module["name"].partition("/")
        for explicit in (module.get("id"), suffix):
            try:
                return int(explicit)
            except TypeError, ValueError:
                continue
        matching = [
            index for index, ams in self.data.items() if ams.reported_model == model
        ]
        return matching[0] if len(matching) == 1 else None

    def _resolve_virtual_slot(self, ams_index: int, tray_index: int) -> tuple[int, int]:
        """Map a rack AMS virtual slot id onto its unit and tray."""
        if ams_index in RACK_AMS_VIRTUAL_SLOT_IDS:
            rack_ams_index = self._rack_ams_index()
            if rack_ams_index is not None:
                return rack_ams_index, 255 - ams_index
        return ams_index, tray_index

    def extruder_ams_slot(self, extruder_id: int) -> tuple[int, int]:
        """The (ams index, tray index) the given extruder points at (0 = right or only, 1 = left)."""
        return self._resolve_virtual_slot(
            self._nozzle_ams_index[extruder_id], self._nozzle_tray_index[extruder_id]
        )

    def extruder_tray(self, extruder_id: int):
        """The AMS tray or external spool the given extruder points at, None when it has none."""
        ams_index, tray_index = self.extruder_ams_slot(extruder_id)
        if ams_index in (255, 254):
            if tray_index == 255:
                return None
            return self._client._device.external_spool[255 - ams_index]
        ams = self.data.get(ams_index)
        if ams is None or not 0 <= tray_index < len(ams.tray):
            return None
        return ams.tray[tray_index]

    def extruder_loaded_tray(self, extruder_id: int):
        """The tray whose filament is in the given extruder, None when it holds none.

        Bambu Studio draws the feed line of each extruder the same way: from the
        slot the extruder points at, only while its filament sensor detects filament.
        """
        if not self.extruder_has_filament(extruder_id):
            return None
        return self.extruder_tray(extruder_id)

    def _active_slot(self) -> tuple[int, int]:
        return self.extruder_ams_slot(self._client._device.extruder.active_nozzle_index)

    def extruder_has_filament(self, extruder_id: int) -> bool:
        """True when the filament sensor of the given extruder detects filament."""
        return self._nozzle_has_filament.get(extruder_id, False)

    def is_slot_loaded(self, ams_index: int, tray_index: int) -> bool:
        """True when any extruder, not only the active one, is loaded from the given slot.

        Same rule as Bambu Studio: the extruder must point at the slot and its
        filament sensor must detect filament.
        """
        return any(
            self._nozzle_has_filament[extruder_id]
            and self._resolve_virtual_slot(
                self._nozzle_ams_index[extruder_id],
                self._nozzle_tray_index[extruder_id],
            )
            == (ams_index, tray_index)
            for extruder_id in (0, 1)
        )

    @property
    def target_ams_index(self):
        active_nozzle = self._client._device.extruder.active_nozzle_index
        return self._resolve_virtual_slot(
            self._nozzle_target_ams_index[active_nozzle], 0
        )[0]

    def _status_description(self) -> str:
        main = (self._ams_status >> 8) & 0xFF
        sub = self._ams_status & 0xFF
        if main == AMS_STATUS_MAIN_FILAMENT_CHANGE:
            return AMS_FILAMENT_CHANGE_STEPS.get(sub, AMS_STATUS_MAIN[main])
        return AMS_STATUS_MAIN.get(main, "unknown")

    @property
    def status(self) -> str:
        """Printer-wide filament status. Unlike the per-AMS status, this also covers
        filament changes that involve no AMS unit, such as the external spool."""
        return self._status_description()

    @property
    def active_ams_index(self):
        return self._active_slot()[0]

    @property
    def active_tray_index(self):
        return self._active_slot()[1]

    @property
    def active_slot(self) -> tuple[int, int]:
        """(ams index, tray index) of the slot feeding the active nozzle, as in the Active tray attributes."""
        return self._active_slot()

    @property
    def active_tray(self):
        return self.extruder_tray(self._client._device.extruder.active_nozzle_index)

    def info_update(self, data) -> bool:
        old_data = f"{self.__dict__}"

        # First determine if this the version info data or the json payload data. We use the version info to determine
        # what devices to add to humidity_index assistant and add all the sensors as entities. And then then json payload data
        # to populate the values for all those entities.

        # The module entries are of this form (P1/X1):
        # {
        #     "name": "ams/0",
        #     "project_name": "",
        #     "sw_ver": "00.00.05.96",
        #     "loader_ver": "00.00.00.00",
        #     "ota_ver": "00.00.00.00",
        #     "hw_ver": "AMS08",
        #     "sn": "<SERIAL>"
        # }
        # AMS Lite of the form:
        # {
        #   "name": "ams_f1/0",
        #   "project_name": "",
        #   "sw_ver": "00.00.07.89",
        #   "loader_ver": "00.00.00.00",
        #   "ota_ver": "00.00.00.00",
        #   "hw_ver": "AMS_F102",
        #   "sn": "**REDACTED**"
        # }

        data_changed = False
        module_list = data.get("module", [])
        for module in module_list:
            name = module["name"]
            index = -1
            model = ""
            rack_ams_model = RACK_AMS_MODULES.get(name.partition("/")[0])
            if rack_ams_model is not None:
                model = rack_ams_model
                index = self._rack_ams_module_index(module, model)
                if index is None:
                    continue
            elif name.startswith("ams/"):
                model = "AMS"
                index = int(name[4:])
            elif name.startswith("ams_f1/"):
                model = "AMS Lite"
                index = int(name[7:])
            elif name.startswith("n3f/"):
                model = "AMS 2 Pro"
                index = int(name[4:])
            elif name.startswith("n3s/"):
                model = "AMS HT"
                index = int(name[4:])

            if index != -1:
                # Sometimes we get incomplete version data. We have to skip if that occurs since the serial number is
                # required as part of the home assistant device identity. An AMS the printer cannot currently identify
                # reports the placeholder "N/A"; it is not a serial, and several units can report it at once.
                if module.get("sn", "") not in AMS_PLACEHOLDER_SERIALS:
                    # May get data before info so create entries if necessary
                    if index not in self.data:
                        data_changed = True
                        self.data[index] = AMSInstance(self._client, model, index)
                    if self.data[index].model != model:
                        data_changed = True
                        self.data[index].model = model
                    if rack_ams_model is not None:
                        self.data[index].set_slot_count(
                            self._client, RACK_AMS_SLOT_COUNT[model]
                        )
                    if self.data[index].serial != module["sn"]:
                        data_changed = True
                        self.data[index].serial = module["sn"]
                    if self.data[index].sw_version != module["sw_ver"]:
                        data_changed = True
                        self.data[index].sw_version = module["sw_ver"]
                    if self.data[index].hw_version != module["hw_ver"]:
                        data_changed = True
                        self.data[index].hw_version = module["hw_ver"]
            elif not self._first_initialization_done:
                self._first_initialization_done = True
                data_changed = True

        data_changed = data_changed or (old_data != f"{self.__dict__}")
        return data_changed

    def print_update(self, data) -> bool:
        old_data = f"{self.__dict__}"

        # AMS json payload is of the form:
        # "ams": {
        #     "ams": [
        #         {
        #             "id": "0",
        #             "humidity": "4",
        #             "temp": "0.0",
        #             "tray": [
        #                 {
        #                     "id": "0",
        #                     "remain": -1,
        #                     "k": 0.019999999552965164,        # P1P only
        #                     "n": 1.399999976158142,           # P1P only
        #                     "tag_uid": "0000000000000000",
        #                     "tray_id_name": "",
        #                     "tray_info_idx": "GFL99",
        #                     "tray_type": "PLA",
        #                     "tray_sub_brands": "",
        #                     "tray_color": "FFFF00FF",         # RRGGBBAA
        #                     "tray_weight": "0",
        #                     "tray_diameter": "0.00",
        #                     "drying_temp": "0",
        #                     "drying_time": "0",
        #                     "bed_temp_type": "0",
        #                     "bed_temp": "0",
        #                     "nozzle_temp_max": "240",
        #                     "nozzle_temp_min": "190",
        #                     "remain": 100,
        #                     "xcam_info": "000000000000000000000000",
        #                     "tray_uuid": "00000000000000000000000000000000"
        #                 },
        #                 {
        #                     "id": "1",
        #                     ...
        #                 },
        #                 {
        #                     "id": "2",
        #                     ...
        #                 },
        #                 {
        #                     "id": "3",
        #                     ...
        #                 }
        #             ]
        #         }
        #     ],
        #     "ams_exist_bits": "1",
        #     "tray_exist_bits": "f",
        #     "tray_is_bbl_bits": "f",
        #     "tray_now": "255",
        #     "tray_read_done_bits": "f",
        #     "tray_reading_bits": "0",
        #     "tray_tar": "255",
        #     "version": 3,
        #     "insert_flag": true,
        #     "power_on_flag": false
        # },

        ams_data = data.get("ams", {})

        extruder_data = data.get("device", {}).get("extruder", {}).get("info")
        if extruder_data is not None:
            for entry in extruder_data:
                if entry.get("id") in (0, 1):
                    if "snow" in entry:
                        ams_index, tray_index = extruder_slot(entry["snow"])
                        self._nozzle_ams_index[entry["id"]] = ams_index
                        self._nozzle_tray_index[entry["id"]] = tray_index
                    if "star" in entry:
                        self._nozzle_target_ams_index[entry["id"]], _ = extruder_slot(
                            entry["star"]
                        )
                    if "info" in entry:
                        # Bit 1 is the filament sensor of this extruder.
                        self._nozzle_has_filament[entry["id"]] = bool(
                            entry["info"] & 0x2
                        )
                        self._extruder_info_reported = True
        else:
            tray_tar = ams_data.get("tray_tar")
            if tray_tar is not None:
                tray_tar = int(tray_tar)
                if tray_tar >= 254:
                    # 255 = no target (unload), 254 = external spool
                    self._nozzle_target_ams_index[0] = 255
                elif tray_tar >= 80:
                    self._nozzle_target_ams_index[0] = tray_tar
                else:
                    self._nozzle_target_ams_index[0] = tray_tar >> 2

            tray_now = ams_data.get("tray_now")
            if tray_now is not None:
                tray_now = int(tray_now)
                if tray_now == 255:
                    # In the legacy mqtt payloads 255 nothing active
                    self._nozzle_ams_index[0] = 255
                    self._nozzle_tray_index[0] = 255
                elif tray_now == 254:
                    # In the legacy mqtt payloads 254 = external spool active
                    self._nozzle_ams_index[0] = 255
                    self._nozzle_tray_index[0] = 0
                elif tray_now >= 80:
                    # AMS HT's are indices 128-135 (0x80-0x87)
                    self._nozzle_ams_index[0] = tray_now
                    self._nozzle_tray_index[0] = 0
                else:
                    # Otherwise we need to shift the index down by 2 to get the correct AMS index
                    self._nozzle_ams_index[0] = tray_now >> 2
                    self._nozzle_tray_index[0] = tray_now & 0x3

        # Printers that don't report per-extruder info have a single extruder
        # whose filament sensor is hw_switch_state.
        if not self._extruder_info_reported and data.get("hw_switch_state") is not None:
            self._nozzle_has_filament[0] = data["hw_switch_state"] != 0

        # Newer AMS payloads and incremental updates may omit legacy fields.
        # Keep existing values when a field is absent/invalid; zone measurements
        # must not be interpreted as a single legacy humidity/temperature value.
        def optional_number(payload, key, converter):
            value = payload.get(key)
            if value is None or isinstance(value, bool):
                return None
            try:
                result = converter(value)
                return result if math.isfinite(result) else None
            except TypeError, ValueError, OverflowError:
                return None

        if isinstance(ams_data, dict):
            ams_list = ams_data.get("ams") or []
            for ams in ams_list:
                if not isinstance(ams, dict):
                    continue
                index = optional_number(ams, "id", int)
                if index is None or index < 0:
                    LOGGER.debug("Ignoring AMS update with invalid or missing id")
                    continue
                # Status can arrive before version metadata.
                if index not in self.data:
                    self.data[index] = AMSInstance(self._client, "Unknown", index)
                instance = self.data[index]
                # Preserve each independently reported drying zone and its slot map.
                for zone in ams.get("zone_info") or []:
                    if not isinstance(zone, dict):
                        continue
                    zone_id = optional_number(zone, "zone_id", int)
                    if zone_id is None or zone_id < 0:
                        continue
                    previous = instance.zones.setdefault(zone_id, {})
                    previous.update(zone)
                info = _parse_ams_info(ams.get("info"))
                if info is not None:
                    instance.ams_type = info & 0xF
                    instance.reported_model = RACK_AMS_TYPES.get(info & 0xF)
                rack_slots = RACK_AMS_SLOT_COUNT.get(instance.reported_model)
                if rack_slots is not None:
                    instance.set_slot_count(self._client, rack_slots)
                elif (
                    instance.model not in RACK_AMS_SLOT_COUNT
                    and ams.get("zone_info")
                    and any(
                        isinstance(t, dict)
                        and optional_number(t, "id", int) in range(4, 9)
                        for t in ams.get("tray") or []
                    )
                ):
                    # A rack AMS of unknown type: make room for the larger one
                    instance.set_slot_count(self._client, RACK_AMS_SLOT_COUNT["AMS 3H"])

                for key, attribute, converter, minimum, maximum in (
                    ("humidity", "humidity_index", int, 1, 5),
                    ("humidity_raw", "humidity", int, 1, 100),
                    ("temp", "temperature", float, 0, 100),
                    ("dry_time", "remaining_drying_time", int, 0, math.inf),
                ):
                    value = optional_number(ams, key, converter)
                    if (
                        value is not None
                        and minimum <= value <= maximum
                        and instance.accept_reading(attribute, value)
                    ):
                        setattr(instance, attribute, value)

                if isinstance(ams.get("dry_sf_reason"), list):
                    instance.dry_sf_reason = ams["dry_sf_reason"]

                dry_setting = ams.get("dry_setting")
                if isinstance(dry_setting, dict):
                    for key, attribute in (
                        ("dry_temperature", "drying_temperature"),
                        ("dry_duration", "drying_duration"),
                    ):
                        value = optional_number(dry_setting, key, int)
                        if value is not None:
                            setattr(instance, attribute, max(value, 0))
                    filament = dry_setting.get("dry_filament")
                    if isinstance(filament, str):
                        instance.drying_filament = filament

                if info is not None:
                    instance.connected_nozzle = AMS_CONNECTED_NOZZLES.get(
                        (info >> 8) & 0xF
                    )

                for tray in ams.get("tray") or []:
                    if not isinstance(tray, dict):
                        continue
                    tray_id = optional_number(tray, "id", int)
                    if tray_id is None or not 0 <= tray_id < len(instance.tray):
                        LOGGER.debug(
                            "Ignoring unsupported AMS tray id: %r", tray.get("id")
                        )
                        continue
                    reported_state = optional_number(tray, "state", int)
                    if reported_state is not None:
                        self._reported_tray_states = {
                            **self._reported_tray_states,
                            (index, tray_id): reported_state,
                        }
                    instance.tray[tray_id].print_update(tray)

            # tray_exist_bits: hex bitmask of slots that physically hold a spool,
            # bit (ams_index * 4 + tray_index) for 4-slot AMS units. Reported even
            # by firmware (e.g. P1S) that never sends the per-tray `state` field.
            # Other units are skipped and keep `exists` unknown: the AMS HT has its
            # own id range, and the AMS 3H (id 32 on the H3C) puts its trays at bit 28
            # rather than 32 * 4, a layout seen on only one printer so far. Bambu Studio
            # has the AMS 3P's at bit 37.
            exist_bits = ams_data.get("tray_exist_bits")
            if exist_bits is not None:
                try:
                    bits = int(str(exist_bits), 16)
                except ValueError:
                    bits = None
                if bits is not None:
                    for ams_index, ams_instance in self.data.items():
                        if ams_index >= 128 or len(ams_instance.tray) != 4:
                            continue
                        for tray_id, ams_tray in enumerate(ams_instance.tray):
                            ams_tray.exists = bool(
                                (bits >> (ams_index * 4 + tray_id)) & 1
                            )

        self._apply_virtual_slots(data.get("vir_slot"))

        if data.get("ams_status") is not None:
            self._ams_status = int(data["ams_status"])

        # ams_status is reported once per printer. A filament change or a loaded filament is attributed to
        # the AMS units involved (current or target tray); other states can't be attributed so go to every unit.
        status = self._status_description()
        is_tray_specific = ((self._ams_status >> 8) & 0xFF) in (
            AMS_STATUS_MAIN_FILAMENT_CHANGE,
            AMS_STATUS_MAIN_ASSIST,
        )

        # Now that we've populated the AMS/Trays (if this is first time through), we must
        # loop over all the ams and trays to set active states correctly.
        for index in self.data:
            if is_tray_specific and index not in (
                self.active_ams_index,
                self.target_ams_index,
            ):
                self.data[index].status = AMS_STATUS_MAIN[AMS_STATUS_MAIN_IDLE]
            else:
                self.data[index].status = status
            self.data[index]._active = index == self.active_ams_index
            for tray_id, tray in enumerate(self.data[index].tray):
                active_tray = (index == self.active_ams_index) and (
                    self.active_tray_index == tray_id
                )
                tray.active = active_tray

        data_changed = old_data != f"{self.__dict__}"
        return data_changed

    def select_default_k_value(
        self, ams_index: int, tray_index: int, filament_id: str
    ) -> bool:
        """Select the filament's default pressure advance (K) value for a slot.

        Bambu Studio sends this after every filament change. Without it the printer keeps
        the K value of the filament that was in the slot before (#2055). Pass ams_index 255
        for the main external spool, 254 for the deputy one on dual nozzle printers.
        """
        from .commands import EXTRUSION_CALI_SEL_TEMPLATE

        if ams_index in EXTERNAL_SPOOL_AMS_IDS:
            # Studio uses the virtual slot id as both ams and tray id here, unlike
            # ams_filament_setting's hardcoded tray_id 254.
            ams_id, slot_id, tray_id = ams_index, 0, ams_index
        elif ams_index >= AMS_HT_FIRST_ID:
            # AMS HT has one slot and Studio uses the AMS id as its tray id.
            ams_id, slot_id, tray_id = ams_index, tray_index, ams_index
        else:
            ams_id, slot_id, tray_id = ams_index, tray_index, ams_index * 4 + tray_index

        diameter = (
            self._client._device.info.active_nozzle_diameter or DEFAULT_NOZZLE_DIAMETER
        )

        command = copy.deepcopy(EXTRUSION_CALI_SEL_TEMPLATE)
        command["print"]["ams_id"] = ams_id
        command["print"]["slot_id"] = slot_id
        command["print"]["tray_id"] = tray_id
        command["print"]["filament_id"] = filament_id
        command["print"]["nozzle_diameter"] = f"{diameter:.1f}"
        return self._client.publish(command)

    def _store_virtual_slots(self, vir_slots) -> None:
        """Remember the latest payload of each rack AMS virtual slot; deltas merge into it."""
        if not isinstance(vir_slots, list):
            return
        for entry in vir_slots:
            if not isinstance(entry, dict):
                continue
            try:
                slot_id = int(entry.get("id"))
            except TypeError, ValueError:
                continue
            if slot_id not in RACK_AMS_VIRTUAL_SLOT_IDS:
                continue
            # A bare id/state entry means the slot was emptied, so stale filament fields must go.
            metadata_only = set(entry.keys()).issubset({"id", "state"})
            previous = {} if metadata_only else self._virtual_slots.get(slot_id, {})
            self._virtual_slots = {
                **self._virtual_slots,
                slot_id: {**previous, **entry},
            }

    def _apply_virtual_slots(self, vir_slots) -> None:
        """Show a spool reported as a virtual slot, such as 2.85 mm ones, on its rack AMS tray (#2253).

        The AMS reports that tray as empty, so the virtual slot is re-applied after every AMS
        update. A spool the AMS itself reports in the tray takes precedence.
        """
        self._store_virtual_slots(vir_slots)
        rack_ams_index = self._rack_ams_index()
        if rack_ams_index is None:
            return
        trays = self.data[rack_ams_index].tray
        overlaid = set()
        for slot_id, entry in self._virtual_slots.items():
            tray_index = 255 - slot_id
            if tray_index >= len(trays):
                continue
            reported_state = self._reported_tray_states.get(
                (rack_ams_index, tray_index), 0
            )
            if ams_tray_spool_loaded(reported_state):
                continue
            tray = trays[tray_index]
            if _virtual_slot_loaded(entry):
                raw_state = entry.get("state")
                tray_payload = {
                    **entry,
                    "id": str(tray_index),
                }
                if raw_state is None or not ams_tray_spool_loaded(int(raw_state)):
                    tray_payload["state"] = RACK_AMS_VIRTUAL_SLOT_LOADED_STATE
                tray.print_update(tray_payload)
                if raw_state is not None:
                    tray.state = int(raw_state)
                tray.exists = True
                overlaid.add(tray_index)
            elif tray_index in self._virtual_overlaid_trays:
                # Back to what the AMS reports for the tray, which is empty.
                tray.print_update({"id": str(tray_index), "state": reported_state})
        self._virtual_overlaid_trays = frozenset(overlaid)


@dataclass
class AMSTray:
    """Return all AMS tray related info"""

    empty: bool
    state: int
    idx: int
    name: str
    type: str
    sub_brands: str
    color: str
    nozzle_temp_min: int
    nozzle_temp_max: int
    _remain: int
    k: float
    tag_uid: str
    tray_uuid: str
    tray_weight: int
    _active: bool
    tray_id_name: str
    cols: list
    ctype: int
    filament_diameter: float | None
    remaining_weight_g: float | None
    dry_temp = int
    dry_time = int
    bed_temp = int

    def __init__(self, client):
        self._client = client
        self.empty = True
        self.state = 8
        self._state_reported = False
        # Physical spool presence from the AMS-level tray_exist_bits mask.
        # None = not reported (yet). Unlike `empty`, this does not depend on
        # filament metadata, so it is True for a freshly inserted spool without
        # an RFID tag on firmware that omits the per-tray `state` field.
        self.exists = None
        self.idx = ""
        self.name = ""
        self.type = ""
        self.sub_brands = ""
        self.color = "00000000"  # RRGGBBAA
        self.nozzle_temp_min = 0
        self.nozzle_temp_max = 0
        self._remain = -1
        self.k = 0
        self.tag_uid = ""
        self.tray_uuid = ""
        self.tray_weight = 0
        self._active = False
        self.tray_id_name = ""
        self.cols = []
        self.ctype = 0
        self.dry_temp = 0
        self.dry_time = 0
        self.bed_temp = 0
        self.filament_diameter: float | None = None
        self.remaining_weight_g: float | None = None

    @property
    def unknown(self) -> bool:
        """True when a spool is loaded but vendor/material/colour are not assigned."""
        return not self.empty and self.name == UNKNOWN_TRAY_LABEL

    @property
    def color_name(self) -> str | None:
        """Bambu Lab's name for the filament color, None when it has none."""
        # cols is not part of every update, so it may belong to an earlier color.
        colors = self.cols if self.color in self.cols else [self.color]
        return get_filament_color_name(self.idx, colors, self.tray_id_name)

    @property
    def remain(self) -> int:
        return self._remain

    @property
    def active(self) -> bool:
        return self._active

    @active.setter
    def active(self, value: bool):
        self._active = value

    @property
    def remain_enabled(self) -> bool:
        return (
            self._client._device.supports_feature(Features.AMS_FILAMENT_REMAINING)
            and self._client._device.home_flag.ams_calibrate_remaining
        )

    def _reset_empty_slot(self) -> None:
        """Clear tray fields when no spool is loaded."""
        self.empty = True
        self.idx = ""
        self.name = "Empty"
        self.type = "Empty"
        self.sub_brands = ""
        self.color = "00000000"
        self.nozzle_temp_min = 0
        self.nozzle_temp_max = 0
        self._remain = -1
        self.tag_uid = ""
        self.tray_uuid = ""
        self.k = 0
        self.tray_weight = 0
        self.tray_id_name = ""
        self.cols = []
        self.ctype = 0
        self.dry_temp = 0
        self.dry_time = 0
        self.bed_temp = 0
        self.filament_diameter = None
        self.remaining_weight_g = None

    def _resolve_tray_name(self, idx: str, tray_type: str) -> str:
        """Human-readable tray name; empty tray_type means unknown (?)."""
        if not tray_type or tray_type in ("", "Empty"):
            return UNKNOWN_TRAY_LABEL
        if idx:
            name = get_filament_name(idx, self._client.slicer_settings.filaments)
            if name not in ("unknown", "Empty"):
                return name
        return tray_type

    def print_update(self, data) -> bool:
        old_data = f"{self.__dict__}"

        metadata_only = ("id" in data) and set(data.keys()).issubset({"id", "state"})

        if "state" in data:
            self._state_reported = True

        if metadata_only:
            self.state = int(data["state"]) if "state" in data else 0
        else:
            if "state" in data:
                self.state = int(data["state"])
            self.idx = data.get("tray_info_idx", self.idx)
            self.type = data.get("tray_type", self.type)
            self.sub_brands = data.get("tray_sub_brands", self.sub_brands)
            if data.get("tray_color", self.color) != self.color:
                # The tag code belongs to the previous color.
                self.tray_id_name = ""
            self.color = data.get("tray_color", self.color)
            self.nozzle_temp_min = data.get("nozzle_temp_min", self.nozzle_temp_min)
            self.nozzle_temp_max = data.get("nozzle_temp_max", self.nozzle_temp_max)
            self._remain = data.get("remain", self._remain)
            self.tag_uid = data.get("tag_uid", self.tag_uid)
            self.tray_uuid = data.get("tray_uuid", self.tray_uuid)
            self.k = data.get("k", self.k)
            self.tray_weight = data.get("tray_weight", self.tray_weight)
            self.tray_id_name = data.get("tray_id_name", self.tray_id_name)
            self.cols = data.get("cols", self.cols)
            self.ctype = data.get("ctype", self.ctype)
            self.dry_temp = data.get(
                "drying_temp", data.get("tray_temp", self.dry_temp)
            )
            self.dry_time = data.get(
                "drying_time", data.get("tray_time", self.dry_time)
            )
            self.bed_temp = data.get("bed_temp", self.bed_temp)

        if "tray_diameter" in data:
            value = data["tray_diameter"]
            try:
                diameter = float(value) if not isinstance(value, bool) else math.nan
                self.filament_diameter = (
                    diameter if math.isfinite(diameter) and diameter > 0 else None
                )
            except TypeError, ValueError, OverflowError:
                self.filament_diameter = None

        if "remain_g" in data:
            value = data["remain_g"]
            try:
                weight = float(value) if not isinstance(value, bool) else math.nan
                self.remaining_weight_g = (
                    weight if math.isfinite(weight) and weight >= 0 else None
                )
            except TypeError, ValueError, OverflowError:
                self.remaining_weight_g = None

        self._resolve_loaded_state(metadata_only)

        return old_data != f"{self.__dict__}"

    def _has_filament_metadata(self) -> bool:
        """True when tray metadata indicates a spool is present.

        Fallback for firmware that never reports a per-tray ``state`` field:
        presence of a filament profile id or a real material type means a
        spool is loaded.
        """
        if self.idx:
            return True
        return bool(self.type) and self.type not in ("", "Empty")

    def _resolve_loaded_state(self, metadata_only: bool) -> None:
        """Determine empty/loaded status.

        Prefer the per-tray ``state`` bitfield when the printer reports one;
        otherwise fall back to filament metadata so printers whose firmware
        omits ``state`` still surface loaded spools instead of showing empty.
        """
        if self._state_reported:
            loaded = ams_tray_spool_loaded(self.state)
        elif metadata_only:
            # Firmware without a state field reports an emptied slot as a bare {"id": n}.
            # The fields from before the spool was removed must not keep it looking loaded.
            loaded = False
        else:
            loaded = self._has_filament_metadata()
        if loaded:
            self.empty = False
            name = self._resolve_tray_name(self.idx, self.type)
            self.name = name
            if name == UNKNOWN_TRAY_LABEL:
                if not self.type or self.type in ("", "Empty"):
                    self.type = UNKNOWN_TRAY_LABEL
                if not self.sub_brands:
                    self.sub_brands = UNKNOWN_TRAY_LABEL
        else:
            self._reset_empty_slot()


@dataclass
class ExternalSpool(AMSTray):
    """Return the virtual tray related info"""

    _index: int

    def __init__(self, client, index: int):
        self._physically_empty = True
        super().__init__(client)
        self._index = index

    @property
    def empty(self) -> bool:
        """True when no spool is mounted. Whether the slot is feeding is in `active`."""
        return self._physically_empty

    @empty.setter
    def empty(self, value: bool) -> None:
        self._physically_empty = bool(value)

    @property
    def in_extruder(self) -> bool:
        """True when an extruder holds filament fed straight from this spool.

        The holder has no sensor of its own and `empty` only says whether a filament
        is assigned to it, so this is the only sign that a spool is really there.
        """
        device = self._client._device
        if device.supports_feature(Features.AMS):
            return device.ams.is_slot_loaded(255 - self._index, 0)
        # Without an AMS the external spool is the only source of its extruder.
        return device.ams.extruder_has_filament(self._index)

    @property
    def active(self) -> bool:
        device = self._client._device
        # Dual-nozzle printers (H2D, X2D, ...) report the tray feeding each nozzle even
        # without an AMS, so the spool on the idle nozzle isn't active (#2181).
        if not (
            device.supports_feature(Features.AMS)
            or device.supports_feature(Features.DUAL_NOZZLES)
        ):
            # Single nozzle and no AMS: this is the only filament source.
            return True
        return (
            device.ams.active_ams_index == (255 - self._index)
            and device.ams.active_tray_index == 0
        )

    @property
    def remain(self) -> int:
        return -1

    @property
    def remain_enabled(self) -> bool:
        return False

    def _reset_empty_slot(self) -> None:
        """Clear tray fields when no external spool is mounted."""
        self._physically_empty = True
        self.idx = ""
        self.name = "Empty"
        self.type = "Empty"
        self.sub_brands = ""
        self.color = "00000000"
        self.nozzle_temp_min = 0
        self.nozzle_temp_max = 0
        self._remain = -1
        self.tag_uid = ""
        self.tray_uuid = ""
        self.k = 0
        self.tray_weight = 0
        self.tray_id_name = ""
        self.cols = []
        self.ctype = 0
        self.dry_temp = 0
        self.dry_time = 0
        self.bed_temp = 0

    def _resolve_loaded_state(self, metadata_only: bool) -> None:
        """External spool: keep filament data; empty only when nothing is mounted."""
        # The holder has no sensor, so blank filament fields mean nothing is mounted.
        if metadata_only or not self._has_filament_metadata():
            self._reset_empty_slot()
            return

        self._physically_empty = False
        name = self._resolve_tray_name(self.idx, self.type)
        self.name = name
        if name == UNKNOWN_TRAY_LABEL:
            if not self.type or self.type in ("", "Empty"):
                self.type = UNKNOWN_TRAY_LABEL
            if not self.sub_brands:
                self.sub_brands = UNKNOWN_TRAY_LABEL

    def print_update(self, data) -> bool:

        # P1P virtual tray example
        # "vt_tray": {
        #     "id": "254",
        #     "tag_uid": "0000000000000000",
        #     "tray_id_name": "",
        #     "tray_info_idx": "GFB99",
        #     "tray_type": "ABS",
        #     "tray_sub_brands": "",
        #     "tray_color": "000000FF",
        #     "tray_weight": "0",
        #     "tray_diameter": "0.00",
        #     "tray_temp": "0",
        #     "tray_time": "0",
        #     "bed_temp_type": "0",
        #     "bed_temp": "0",
        #     "nozzle_temp_max": "280",
        #     "nozzle_temp_min": "240",
        #     "remain": 100,
        #     "xcam_info": "000000000000000000000000",
        #     "tray_uuid": "00000000000000000000000000000000",
        #     "remain": 0,
        #     "k": 0.029999999329447746,
        #     "n": 1.399999976158142
        # },
        #
        # This is exact same data as the AMS exposes so we can just defer to the AMSTray object
        # to parse this json.

        # H2D virtual tray example
        # "vir_slot": [
        # {
        #     "bed_temp": "0",
        #     "bed_temp_type": "0",
        #     "cali_idx": -1,
        #     "cols": [
        #     "76D9F4FF"
        #     ],
        #     "ctype": 0,
        #     "drying_temp": "0",
        #     "drying_time": "0",
        #     "id": "254",
        #     "nozzle_temp_max": "240",
        #     "nozzle_temp_min": "190",
        #     "remain": 0,
        #     "tag_uid": "0000000000000000",
        #     "total_len": 330000,
        #     "tray_color": "76D9F4FF",
        #     "tray_diameter": "1.75",
        #     "tray_id_name": "",
        #     "tray_info_idx": "GFA01",
        #     "tray_sub_brands": "",
        #     "tray_type": "PLA",
        #     "tray_uuid": "00000000000000000000000000000000",
        #     "tray_weight": "0",
        #     "xcam_info": "000000000000000000000000"
        # },
        # {
        # ...
        #     "id": "254",

        received_virtual_tray_data = False

        if data.get("vir_slot") is not None:
            for vir_slot in data.get("vir_slot"):
                id = int(vir_slot.get("id"))
                if id == (255 - self._index):
                    tray_data = vir_slot
                    received_virtual_tray_data = super().print_update(tray_data)
        else:
            tray_data = data.get("vt_tray", {})
            if len(tray_data) != 0:
                received_virtual_tray_data = super().print_update(tray_data)

        return received_virtual_tray_data


@dataclass
class Speed:
    """Return speed profile information"""

    _id: int
    name: str
    modifier: int

    def __init__(self, client):
        self._client = client
        self._id = 2
        self.name = get_speed_name(2)
        self.modifier = 100

    def print_update(self, data) -> bool:
        old_data = f"{self.__dict__}"

        self._id = int(data.get("spd_lvl", self._id))
        self.name = get_speed_name(self._id)
        self.modifier = int(data.get("spd_mag", self.modifier))

        return old_data != f"{self.__dict__}"

    def SetSpeed(self, option: str):
        for id, speed in SPEED_PROFILE.items():
            if option == speed:
                self._id = id
                self.name = speed
                command = copy.deepcopy(SPEED_PROFILE_TEMPLATE)
                command["print"]["param"] = f"{id}"
                self._client.publish(command)
                self._client.callback("event_speed_update")


@dataclass
class StageAction:
    """Return Stage Action information"""

    _id: int
    _print_type: str
    _gcode_state: str
    description: str

    def __init__(self):
        self._id = 255
        self._print_type = ""
        self._gcode_state = ""
        self.planned = []
        self.step = None
        self.description = get_current_stage(self._id)

    def print_update(self, data) -> bool:
        old_data = f"{self.__dict__}"

        self._print_type = data.get("print_type", self._print_type)
        if self._print_type.lower() not in PRINT_TYPE_OPTIONS:
            self._print_type = "unknown"
        self._gcode_state = data.get("gcode_state", self._gcode_state)

        old_stage_id = self._id
        # New way it is presented
        self._id = int((data.get("stage") or {}).get("_id", self._id))
        # Old way it's presented
        self._id = int(data.get("stg_cur", self._id))
        is_running = self._gcode_state == "RUNNING"
        if (self._print_type == "idle") and (self._id == 0) and not is_running:
            # On boot the printer reports stg_cur == 0 incorrectly instead of 255. Attempt to correct for this.
            # A running print can also report print_type idle (seen on a P1S after a reconnect), where 0 is
            # the real printing stage, so leave it alone then.
            self._id = 255
        if self._gcode_state == "FAILED":
            # After a cancelled print the printer keeps reporting the stage it was in. Nothing is running.
            self._id = 255
        self._update_step(data)
        self.description = get_current_stage(self._id)
        if self.description == "unknown" and self._id not in (255, -1):
            # Log only on a stage transition to identify new printer stages
            # without flooding the logs with repeated MQTT updates.
            if old_stage_id != self._id:
                LOGGER.debug("Unknown printer stage ID: %s", self._id)

        return old_data != f"{self.__dict__}"

    def _update_step(self, data) -> None:
        # stg lists the stages the printer plans to run before it starts printing,
        # e.g. [29, 2, 13, 11, 4, 8, 14, 3, 54, 1, 51]. stg_cur walks through it.
        planned = data.get("stg")
        if isinstance(planned, list):
            planned = [int(stage) for stage in planned]
            if planned != self.planned:
                self.planned = planned
                self.step = None
        if self._id not in self.planned:
            self.step = None
            return
        # Search forward from the current step so a stage that appears twice
        # in the plan counts on rather than jumping back.
        start = self.step - 1 if self.step else 0
        if self._id in self.planned[start:]:
            self.step = self.planned.index(self._id, start) + 1
        else:
            self.step = self.planned.index(self._id) + 1

    @property
    def attributes(self) -> dict:
        """Planned pre-print stages and the 1-based position of the current one."""
        if not self.planned:
            return {}
        return {
            "planned_stages": [get_current_stage(stage) for stage in self.planned],
            "step": self.step,
            "total_steps": len(self.planned),
        }


@dataclass
class HMSList:
    """Return all HMS related info"""

    _errors: dict

    def __init__(self, client):
        self._client = client
        self._errors = {}
        self._errors["Count"] = 0
        self._hms_list = []
        self._device_type = None
        self._user_language = None

    def print_update(self, data) -> bool:
        # Example payload:
        # "hms": [
        #     {
        #         "attr": 50331904, # In hex this is 0300 0100
        #         "code": 65543     # In hex this is 0001 0007
        #     }
        # ],
        # So this is HMS_0300_0100_0001_0007:
        # https://wiki.bambulab.com/en/x1/troubleshooting/hmscode/0300_0100_0001_0007
        # 'The heatbed temperature is abnormal; the sensor may have an open circuit.'

        if "hms" not in data.keys():
            return False

        hms_list = data.get("hms", [])
        device_type = self._client._device.info.device_type
        user_language = self._client.user_language
        if (
            hms_list == self._hms_list
            and user_language == self._user_language
            and device_type == self._device_type
        ):
            # No change
            return False

        LOGGER.debug(f"Parsing {hms_list=}")
        errors = {}

        index: int = 0
        for hms in hms_list:
            attr = int(hms["attr"])
            code = int(hms["code"])
            hms_notif = HMSNotification(
                device_type=device_type,
                user_language=user_language,
                attr=attr,
                code=code,
            )
            if hms_notif.hms_code in HMS_STATUS_CODES:
                LOGGER.debug(
                    "Skipping HMS notification with code %s (not an error).",
                    hms_notif.hms_code,
                )
                continue
            if not hms_notif.hms_error:
                LOGGER.debug(
                    "Skipping HMS notification with code %s (no text).",
                    hms_notif.hms_code,
                )
                continue  # skip invalid entries

            index = index + 1
            errors[f"{index}-Code"] = f"HMS_{hms_notif.hms_code}"
            errors[f"{index}-Error"] = hms_notif.hms_error
            errors[f"{index}-Wiki"] = hms_notif.wiki_url
            errors[f"{index}-Severity"] = hms_notif.severity
            # LOGGER.debug(f"HMS error for '{hms_notif.module}' and severity '{hms_notif.severity}': HMS_{hms_notif.hms_code}")
            # errors[f"{index}-Module"] = hms_notif.module # commented out to avoid bloat with current structure

        errors["Count"] = index
        self._hms_list = hms_list
        self._user_language = user_language
        self._device_type = device_type

        if self._errors != errors:
            LOGGER.debug("Updating HMS error list.")
            self._errors = errors
            if self._errors["Count"] != 0:
                LOGGER.debug(f"HMS ERRORS: {errors}")
            self._client.callback("event_printer_error")
            return True

        return False

    @property
    def errors(self) -> dict:
        # LOGGER.debug(f"PROPERTYCALL: get_hms_errors")
        return self._errors

    @property
    def error_count(self) -> int:
        return self._errors["Count"]


@dataclass
class PrintError:
    """Return all print_error related info"""

    _error: dict

    def __init__(self, client):
        self._error = None
        self._code = 0
        self._client = client

    def print_update(self, data) -> bool:
        # Example payload:
        # "print_error": 117473286
        # So this is 07008006 which we make more human readable to 0700-8006
        # https://e.bambulab.com/query.php?lang=en
        # 'Unable to feed filament into the extruder. This could be due to entangled filament or a stuck spool. If not, please check if the AMS PTFE tube is connected.'

        if "print_error" in data.keys():
            errors = None
            code = data.get("print_error")
            self._code = int(code or 0)
            if code != 0:
                code = f"{int(code):08X}"
                code = f"{code[:4]}_{code[4:]}"
                errors = {}
                errors["code"] = code
                error_text = get_print_error_text(
                    code,
                    self._client._device.info.device_type,
                    self._client.user_language,
                )
                errors["error"] = error_text
                if error_text == "unknown":
                    # Suppress unknown errors as they get fired when there are no errors.
                    errors = None

            if self._error != errors:
                self._error = errors
                self._client.callback("event_print_error")

        # We send the error event directly so always return False for the general data event.
        return False

    @property
    def error(self) -> dict:
        return self._error

    @property
    def on(self) -> int:
        return self._error is not None

    @property
    def awaiting_filament_load_confirmation(self) -> bool:
        """The printer is waiting for Retry / Continue after loading an external spool."""
        from .const import FILAMENT_LOAD_CONFIRMATION_ERRORS

        return self._code in FILAMENT_LOAD_CONFIRMATION_ERRORS


@dataclass
class HMSNotification:
    """Return an HMS object and all associated details"""

    attr: int
    code: int

    def __init__(
        self, device_type: Printers | str, user_language: str, attr: int, code: int
    ):
        self._device_type = device_type
        self._user_language = user_language
        self.attr = attr
        self.code = code

    @property
    def severity(self):
        return get_HMS_severity(self.code)

    @property
    def module(self):
        return get_HMS_module(self.attr)

    @property
    def hms_code(self):
        if self.attr > 0 and self.code > 0:
            return f"{int(self.attr / 0x10000):0>4X}_{self.attr & 0xFFFF:0>4X}_{int(self.code / 0x10000):0>4X}_{self.code & 0xFFFF:0>4X}"  # 0300_0100_0001_0007
        return ""

    @property
    def hms_error(self) -> str:
        error_text = get_HMS_error_text(
            self.hms_code, self._device_type, self._user_language
        )
        return error_text

    @property
    def wiki_url(self):
        if self.attr > 0 and self.code > 0:
            return get_wiki_url_for_hms_error(self.hms_code, self._device_type)
        return ""


@dataclass
class ChamberImage:
    """Returns the latest jpeg data from the P1P camera"""

    def __init__(self, client):
        self._client = client
        self._bytes = bytearray()
        self._image_last_updated = None

    def set_image(self, bytes):
        self._bytes = bytes
        self._image_last_updated = datetime.now()
        self._client.callback("event_printer_chamber_image_update")

    def get_image(self) -> bytearray:
        return self._bytes.copy()

    def get_last_update_time(self) -> datetime:
        return self._image_last_updated


@dataclass
class CoverImage:
    """Returns the cover image from the Bambu API or FTP"""

    def __init__(self, client):
        self._client = client
        self._bytes = bytearray()
        self._image_last_updated = None
        self._client.callback("event_printer_cover_image_update")

    def set_image(self, bytes):
        self._bytes = bytes
        # With no image the entity goes unavailable, so cards hide the cover instead of
        # showing a broken image until the page is reloaded.
        self._image_last_updated = datetime.now() if bytes else None
        self._client.callback("event_printer_cover_image_update")

    def get_image(self) -> bytearray:
        return self._bytes

    def get_last_update_time(self) -> datetime:
        return self._image_last_updated


@dataclass
class PickImage:
    """Returns the object pick image from the FTP"""

    def __init__(self, client):
        self._client = client
        self._bytes = bytearray()
        self._image_last_updated = datetime.now()
        self._client.callback("event_printer_pick_image_update")

    def set_image(self, bytes):
        self._bytes = bytes
        self._image_last_updated = datetime.now()
        self._client.callback("event_printer_pick_image_update")

    def get_image(self) -> bytearray:
        return self._bytes

    def get_last_update_time(self) -> datetime:
        return self._image_last_updated


@dataclass
class HomeFlag:
    """Contains parsed _values from the homeflag sensor"""

    _value: int
    _sw_ver: str
    _device_type: str
    _fired_missing_sdcard_event: bool

    def __init__(self, client):
        self._value = 0
        self._client = client
        self._sw_ver = ""
        self._device_type = client._device_type
        self._fired_missing_sdcard_event = False
        self.reported_storage: list[dict] | None = None
        self._external_storage_kib: dict[str, int | None] = {
            "total": None,
            "free": None,
        }
        # True once the printer has sent the tl_external_*_kb camera counters at all.
        self._reports_external_capacity = False

    def info_update(self, data):
        modules = data.get("module", [])
        self._device_type = get_printer_type(modules, self._device_type)
        self._sw_ver = get_sw_version(modules, self._sw_ver)

    def print_update(self, data: dict) -> bool:
        old_data = f"{self.__dict__}"
        self._value = int(data.get("home_flag", str(self._value)))
        storage = (data.get("device") or {}).get("storage")
        if isinstance(storage, list):
            # Keep protocol values as reported; do not assume capacity units or
            # infer an SD card from a USB device. Missing delta fields preserve it.
            self.reported_storage = [
                {key: entry[key] for key in ("name", "total", "used") if key in entry}
                for entry in storage
                if isinstance(entry, dict)
            ]
            if self.usb_connected is False:
                self._external_storage_kib = {"total": None, "free": None}
        cam = (data.get("device") or {}).get("cam") or {}
        for metric in ("total", "free"):
            key = f"tl_external_{metric}_kb"
            if key in cam:
                self._reports_external_capacity = True
            if key in cam and self.usb_connected is not False:
                value = cam[key]
                try:
                    # Bambu Studio's DevStorage reads these explicit KB fields;
                    # leave device.storage's undocumented capacity units alone.
                    capacity = (
                        int(value) if not isinstance(value, (bool, float)) else -1
                    )
                    self._external_storage_kib[metric] = (
                        capacity if capacity >= 0 else None
                    )
                except TypeError, ValueError, OverflowError:
                    self._external_storage_kib[metric] = None
        if self.sdcard_status == "missing":
            if not self._fired_missing_sdcard_event:
                self._fired_missing_sdcard_event = True
                self._client.callback("event_printer_missing_sdcard")
        else:
            self._fired_missing_sdcard_event = False
        return old_data != f"{self.__dict__}"

    @property
    def usb_connected(self) -> bool | None:
        """Presence reported by the storage list, not a writable/health test."""
        if self.reported_storage is None:
            return None
        return any(entry.get("name") == "usb" for entry in self.reported_storage)

    @property
    def reports_external_capacity(self) -> bool:
        """Whether the printer sends the external storage counters (tl_external_*_kb)."""
        return self._reports_external_capacity

    def usb_capacity_kib(self, metric: str) -> int | None:
        """External timelapse storage counters, only attributed to present external storage.

        Printers that report a device.storage list (Swaptek) need a USB entry there.
        Printers without that list (e.g. P2S) fall back to the legacy storage flag in
        home_flag, which the P2S also sets for a USB stick.
        """
        present = self.usb_connected
        if present is None:
            present = self.sdcard_status == "normal"
        if present is not True:
            return None
        total = self._external_storage_kib["total"]
        free = self._external_storage_kib["free"]
        if total is None or total <= 0:
            return None
        if metric == "total":
            return total
        if free is None or free > total:
            return None
        if metric == "free":
            return free
        if metric == "used":
            return total - free
        return None

    @property
    def sdcard_status(self) -> str:
        if self._device_type in SWAPTEK_TOOL_COUNT:
            # The legacy SD-card flag is not a USB/internal-storage health check.
            return "not_applicable"
        if self._device_type in LASER_ENGRAVERS:
            # The R1 has no SD card, and its home_flag bits don't match the printers' meanings.
            return "not_applicable"
        if (self._value & Home_Flag_Values.SD_CARD_ABNORMAL) != 0:
            return "abnormal"
        if (self._value & Home_Flag_Values.SD_CARD_PRESENT) != 0:
            return "normal"
        return "missing"

    @property
    def x_axis_homed(self) -> bool:
        return (self._value & Home_Flag_Values.X_AXIS) != 0

    @property
    def y_axis_homed(self) -> bool:
        return (self._value & Home_Flag_Values.Y_AXIS) != 0

    @property
    def z_axis_homed(self) -> bool:
        return (self._value & Home_Flag_Values.Z_AXIS) != 0

    @property
    def homed(self) -> bool:
        return self.x_axis_homed and self.y_axis_homed and self.z_axis_homed

    @property
    def is_220V(self) -> bool:
        return (self._value & Home_Flag_Values.VOLTAGE220) != 0

    @property
    def xcam_autorecovery_steploss(self) -> bool:
        return (self._value & Home_Flag_Values.XCAM_AUTO_RECOVERY_STEP_LOSS) != 0

    @property
    def camera_recording(self) -> bool:
        return (self._value & Home_Flag_Values.CAMERA_RECORDING) != 0

    @property
    def ams_calibrate_remaining(self) -> bool:
        return (self._value & Home_Flag_Values.AMS_CALIBRATE_REMAINING) != 0

    @property
    def ams_auto_switch_filament(self) -> bool:
        return (self._value & Home_Flag_Values.AMS_AUTO_SWITCH) != 0

    @property
    def wired_network_connection(self):
        return (self._value & Home_Flag_Values.WIRED_NETWORK) != 0

    @property
    def xcam_prompt_sound(self) -> bool:
        return (self._value & Home_Flag_Values.XCAM_ALLOW_PROMPT_SOUND) != 0

    @property
    def supports_motor_noise_calibration(self) -> bool:
        return (self._value & Home_Flag_Values.SUPPORTS_MOTOR_CALIBRATION) != 0

    @property
    def p1s_upgrade_supported(self) -> bool:
        return (self._value & Home_Flag_Values.SUPPORTED_PLUS) != 0

    @property
    def p1s_upgrade_installed(self) -> bool:
        return (self._value & Home_Flag_Values.INSTALLED_PLUS) != 0


@dataclass
class PrintFun:
    """Contains parsed _values from the print->fun sensor"""

    _value: str
    _int_value: int
    _encryption_enabled: bool
    _fired_encryption_enabled_event: bool
    _flag3_authorization_control: bool
    _fun2_value: str

    def __init__(self, client):
        self._value = ""
        self._fun2_value = ""
        self._client = client
        self._encryption_enabled = False
        self._int_value: int = 0
        self._fired_encryption_enabled_event = False
        self._flag3_authorization_control = False

    def print_update(self, data: dict) -> bool:
        old_data = f"{self.__dict__}"
        self._value = data.get("fun", str(self._value))
        self._int_value = int(self._value, 16) if self._value else 0

        # "fun2" is only present in full status frames, so keep the last value.
        fun2 = data.get("fun2")
        if isinstance(fun2, str):
            self._fun2_value = fun2

        # Some firmware reports an empty "fun" and signals the newer authorization
        # control system through bit 16 of "flag3" instead. "flag3" is only present
        # in full status frames, so keep the last value across incremental frames,
        # but follow it both ways: enabling developer mode clears the bit.
        flag3 = data.get("flag3")
        if isinstance(flag3, int):
            self._flag3_authorization_control = (
                flag3 & Print_Flag3_Values.AUTHORIZATION_CONTROL_ENABLED
            ) != 0

        if self._value:
            # "fun" is authoritative whenever the printer reports it.
            self._encryption_enabled = (
                self._int_value & Print_Fun_Values.MQTT_SIGNATURE_REQUIRED
            ) != 0
        else:
            self._encryption_enabled = self._flag3_authorization_control

        if self._encryption_enabled and not self._fired_encryption_enabled_event:
            self._fired_encryption_enabled_event = True
            self._client.callback("event_printer_mqtt_encryption_enabled")
        elif not self._encryption_enabled and self._fired_encryption_enabled_event:
            # Signing is no longer required (e.g. developer mode was turned on). The
            # control entities were skipped at setup, so let the coordinator reload.
            self._fired_encryption_enabled_event = False
            self._client.callback("event_printer_mqtt_encryption_disabled")

        return old_data != f"{self.__dict__}"

    @property
    def mqtt_signature_required(self) -> bool:
        return self._encryption_enabled

    @property
    def remote_drying_advertised(self) -> bool:
        """Whether the firmware advertises remote AMS drying (Bambu Studio's condition).

        A missing flag doesn't prove that the command is ignored: drying starts on an X1C
        that doesn't advertise it (PR #2411). Use Features.AMS_REMOTE_DRYING instead.
        """
        from .const import Print_Fun2_Values

        try:
            fun2 = int(
                self._fun2_value.strip().removeprefix("0x").removeprefix("0X"), 16
            )
        except ValueError:
            return False
        return (fun2 & Print_Fun2_Values.REMOTE_DRYING) != 0


# Example custom filament;
# {
#   "setting_id": "PFUS9be9e18f81828a",
#   "version": "1.9.0.2",
#   "update_time": "2024-03-30 11:54:22",
#   "name": "ELEGOO PLA Black @Bambu Lab X1 Carbon 0.6 nozzle",
#   "nickname": null,
#   "base_id": null,
#   "filament_vendor": "ELEGOO",
#   "filament_id": "P9816594",
#   "filament_type": "PLA",
#   "filament_is_support": false,
#   "nozzle_temperature": [
#     190,
#     240
#   ],
#   "nozzle_hrc": 3
# },


class SlicerSettings:
    custom_filaments: dict = field(default_factory=dict)

    def __init__(self, client, startup_delay: float = 0):
        from .learned_filaments import get_learned_filament_store

        self._client = client
        self.custom_filaments = {}
        self._startup_delay = max(0, startup_delay)
        self._startup_delay_pending = True
        # Filaments seen in print files. The only source of custom filament names in LAN mode.
        self.learned = get_learned_filament_store(
            getattr(client, "custom_filament_store_path", None)
        )
        self.learned.add_listener(self._on_filaments_learned)

    def _on_filaments_learned(self, filament_ids: set):
        """Rename loaded trays that fell back to their type for a filament just learned.

        Without this a tray keeps showing "PLA" until the printer happens to resend it."""
        device = getattr(self._client, "_device", None)
        if device is None:
            return
        trays = list(device.external_spool)
        for ams in list(device.ams.data.values()):
            trays.extend(tray for tray in ams.tray if tray is not None)
        renamed = False
        for tray in trays:
            if tray.idx in filament_ids and tray.name == tray.type:
                tray.name = tray._resolve_tray_name(tray.idx, tray.type)
                renamed = renamed or tray.name != tray.type
        if renamed:
            self._client.callback("event_printer_data_update")

    @property
    def filaments(self):
        """Custom filaments by id. Cloud presets win over ones learned from print files."""
        return {**self.learned.filaments, **self.custom_filaments}

    def _load_custom_filaments(self, slicer_settings: dict):
        from .learned_filaments import FilamentInfo

        filaments = slicer_settings.get("filament")
        if filaments is not None:
            # Build the new set aside and swap it in whole, so readers on other threads
            # never see it empty or half loaded.
            custom_filaments = {}
            private_filaments = filaments.get("private", {})
            for filament in private_filaments:
                if filament.get("filament_id", "") != "":
                    name = filament["name"]
                    if " @" in name:
                        name = name[: name.index(" @")]
                    id = filament["filament_id"]
                    custom_filaments[id] = FilamentInfo(
                        name=name,
                        filament_vendor=filament["filament_vendor"],
                        filament_type=filament["filament_type"],
                        filament_density=0,
                        nozzle_temperature=0,
                        nozzle_temperature_range_high=filament["nozzle_temperature"][1],
                        nozzle_temperature_range_low=filament["nozzle_temperature"][0],
                    )
            self.custom_filaments = custom_filaments
            LOGGER.debug(f"Got {len(custom_filaments)} custom filaments.")
        else:
            LOGGER.debug(f"Received no filament data: {filaments}")

    # Slicer settings are account-level, so every printer on one account requests them
    # within seconds of a restart and the cloud answers some with 429. Spread the
    # initial requests out and retry transient failures with backoff and jitter (#2304).
    MAX_ATTEMPTS = 5
    RETRY_DELAY_S = (30, 60)

    def update(self):
        """Load slicer settings. Runs on its own thread, so sleeping here is safe.

        This runs on every printer reconnect, so the filaments already loaded are kept
        until a fetch succeeds (#2338)."""
        if self._client.bambu_cloud.auth_token == "":
            self.custom_filaments = {}
            return

        printer = f"{self._client._device.info.device_type} / {self._client._serial}"
        LOGGER.debug(f"Loading slicer settings for {printer}")
        if self._startup_delay_pending:
            self._startup_delay_pending = False
            if self._startup_delay:
                time.sleep(self._startup_delay)

        for attempt in range(1, self.MAX_ATTEMPTS + 1):
            try:
                slicer_settings = self._client.bambu_cloud.get_slicer_settings()
            except CloudAuthError as e:
                LOGGER.debug(
                    f"Bambu Cloud rejected the token loading slicer settings for {printer}: {e}"
                )
                self._client.callback("event_printer_bambu_authentication_failed")
                return

            if slicer_settings is not None:
                self._load_custom_filaments(slicer_settings)
                self._client.callback("event_printer_bambu_authentication_succeeded")
                return

            if attempt < self.MAX_ATTEMPTS:
                delay = random.uniform(*self.RETRY_DELAY_S) * attempt
                LOGGER.debug(
                    f"Slicer settings fetch for {printer} failed (attempt {attempt}), retrying in {delay:.0f}s"
                )
                time.sleep(delay)

        LOGGER.warning(
            f"Could not load slicer settings for {printer} after {self.MAX_ATTEMPTS} attempts "
            "(transient Bambu Cloud error, not an authentication failure). Custom filaments "
            "will not be refreshed until the printer reconnects."
        )


class FilamentInventory:
    """Parsed account-level filament inventory from the Bambu cloud
    ('Filament Manager'). Driven by BambuFilamentCoordinator, not MQTT."""

    def __init__(self):
        self.spools: list[dict] = []
        self.groups: list[dict] = []
        self.total_spool_count: int = 0
        self.total_remaining_g: int = 0
        self.raw_data: dict | None = None

    @staticmethod
    def _str(hit: dict, key: str) -> str:
        # The API returns explicit JSON null for some fields (e.g. "colors":
        # null on manual entries), and any field could plausibly be null. A
        # plain .get(key, "") returns None when the key is present-but-null, so
        # always coerce: missing OR null -> "".
        value = hit.get(key)
        return value if isinstance(value, str) else ""

    @staticmethod
    def _int(hit: dict, key: str, default: int = 0) -> int:
        # Coerce missing/null/non-numeric to default; tolerate numeric strings.
        value = hit.get(key, default)
        if value is None:
            return default
        try:
            return int(value)
        except TypeError, ValueError:
            return default

    @classmethod
    def _parse_spool(cls, hit: dict) -> dict:
        remaining_g = cls._int(hit, "netWeight")
        total_g = cls._int(hit, "totalNetWeight")
        remaining_pct = (
            min(100, max(0, int(round((remaining_g / total_g) * 100))))
            if total_g > 0
            else 0
        )
        return {
            "id": hit.get("id"),
            "rfid": cls._str(hit, "RFID"),
            "vendor": cls._str(hit, "filamentVendor"),
            "name": cls._str(hit, "filamentName"),
            "type": cls._str(hit, "filamentType"),
            "filament_id": cls._str(hit, "filamentId"),
            "color": cls._str(hit, "color"),
            # Manual entries send "colors": null (key present, value null), so
            # `.get("colors", [])` would return None. `or []` coerces both the
            # missing-key and explicit-null cases to an empty list.
            "colors": hit.get("colors") or [],
            "color_type": cls._int(hit, "colorType"),
            "remaining_g": remaining_g,
            "total_g": total_g,
            "remaining_pct": remaining_pct,
            "tray_id_name": cls._str(hit, "trayIdName"),
            "note": cls._str(hit, "note"),
            "updated_at": cls._int(hit, "updatedAt"),
        }

    def update(self, payload: dict | None) -> None:
        """Replace inventory from a raw cloud payload (or None on fetch failure)."""
        self.raw_data = payload
        hits = (payload or {}).get("hits", []) or []

        # Skip any non-dict entry defensively (e.g. a null in the hits array).
        spools = [self._parse_spool(h) for h in hits if isinstance(h, dict)]

        groups_by_key = {}
        for spool in spools:
            key = (spool["vendor"], spool["name"])
            group = groups_by_key.get(key)
            if group is None:
                group = {
                    "vendor": spool["vendor"],
                    "name": spool["name"],
                    "count": 0,
                    "total_remaining_g": 0,
                    "spools": [],
                }
                groups_by_key[key] = group
            group["count"] += 1
            group["total_remaining_g"] += spool["remaining_g"]
            group["spools"].append(spool)

        self.spools = spools
        self.groups = list(groups_by_key.values())
        self.total_spool_count = len(spools)
        self.total_remaining_g = sum(s["remaining_g"] for s in spools)


class ExtruderTool:
    """Contains parsed _values from the ext_tool sensor"""

    state: str

    def __init__(self, client):
        self._client = client
        self.state = None

    def print_update(self, data):
        # Handle ext_tool update
        old_data = f"{self.__dict__}"

        if "device" in data and "ext_tool" in data["device"]:
            ext_tool = data["device"]["ext_tool"]
            mount = ext_tool.get("mount")
            tool_type = ext_tool.get("type")
            if mount == 0:
                self.state = "none"
            elif mount == 1 and tool_type == "LB00":
                self.state = "laser10"
            elif mount == 1 and tool_type == "LB01":
                self.state = "laser40"
            elif mount == 1 and tool_type == "CP00":
                self.state = "cutter"
            elif mount == 1 and tool_type:
                self.state = None

        return old_data != f"{self.__dict__}"


# 2D.cur_stage.state value once a laser/cutter job has finished or been cancelled.
PROCESSING_2D_STAGE_IDLE = 0


class Processing2D:
    """Laser and cutter (2D) job details from the '2D' block (H2D Laser Edition)."""

    def __init__(self, client):
        self._client = client
        self.material: str | None = None
        self._steps: list = []
        self._stage: dict = {}

    def print_update(self, data) -> bool:
        two_d = data.get("2D")
        if not isinstance(two_d, dict):
            return False
        old_data = (self.material, self.check_in_required, self.check_in_remaining)

        material = two_d.get("material")
        if isinstance(material, dict) and "tar_name" in material:
            self.material = material.get("tar_name") or None
        steps = two_d.get("bs", {}).get("bi")
        if isinstance(steps, list):
            self._steps = steps
        stage = two_d.get("cur_stage")
        if isinstance(stage, dict):
            self._stage = {**self._stage, **stage}

        return old_data != (
            self.material,
            self.check_in_required,
            self.check_in_remaining,
        )

    @property
    def check_in_required(self) -> bool:
        """True while the active step needs periodic check-ins (flammable material)."""
        if (
            self._stage.get("state", PROCESSING_2D_STAGE_IDLE)
            == PROCESSING_2D_STAGE_IDLE
        ):
            return False
        idx = self._stage.get("idx")
        step = next(
            (s for s in self._steps if isinstance(s, dict) and s.get("idx") == idx),
            None,
        )
        return bool(step and step.get("clock_in"))

    @property
    def check_in_remaining(self) -> int | None:
        """Seconds left before the printer pauses for a missed check-in."""
        if not self.check_in_required:
            return None
        return self._stage.get("clock_in_time")


class LaserStatus:
    """Status the Bambu Lab R1 laser reports under print.device and print.task_info (#2552).

    Read from captures of a single R1 on firmware 01.01.01.00. Only fields whose meaning held
    across every capture are interpreted; the rest are passed through as raw values.
    """

    def __init__(self, client):
        self._client = client
        self.task_type: int | None = None
        # 2D.cur_stage: the current step of a laser job.
        self.stage_progress: int | None = None
        self.stage_remaining_time: int | None = None
        # device.fan: exhaust fan. Read 1600 through a job and ran on for ~46s after it.
        self.exhaust_fan_speed: int | None = None
        # device.water_cool
        self.water_cooling_state: int | None = None
        self.water_temperature: float | None = None
        self.water_flow_rate: int | None = None
        self.water_level: int | None = None
        # device.fire_ext (Auto Fire Extinguishing System). Its "state" is deliberately not
        # read: it sat at 2 and blipped to 6 for ~2s at the start of a job, and the
        # extinguisher self-check didn't change it, so its meaning is unknown.
        self.fire_extinguisher_connected: bool | None = None
        self.fire_extinguisher_error: int | None = None
        # device.laser.power: the fitted module's rating (55 on a 55 W R1), not live output.
        self.laser_power: int | None = None

    def print_update(self, data) -> bool:
        old_data = f"{self.__dict__}"

        task_info = data.get("task_info")
        if isinstance(task_info, dict) and "task_type" in task_info:
            self.task_type = task_info.get("task_type")

        two_d = data.get("2D")
        if isinstance(two_d, dict):
            stage = two_d.get("cur_stage")
            if isinstance(stage, dict):
                self.stage_progress = stage.get("process", self.stage_progress)
                self.stage_remaining_time = stage.get(
                    "left_time", self.stage_remaining_time
                )

        device = data.get("device")
        if isinstance(device, dict):
            if "fan" in device:
                self.exhaust_fan_speed = device.get("fan")
            water_cool = device.get("water_cool")
            if isinstance(water_cool, dict):
                self.water_cooling_state = water_cool.get(
                    "state", self.water_cooling_state
                )
                self.water_temperature = water_cool.get(
                    "water_tmpr", self.water_temperature
                )
                self.water_flow_rate = water_cool.get("flow_rate", self.water_flow_rate)
                self.water_level = water_cool.get("water_level", self.water_level)
            fire_ext = device.get("fire_ext")
            if isinstance(fire_ext, dict):
                if "connect_flag" in fire_ext:
                    self.fire_extinguisher_connected = fire_ext["connect_flag"] == 1
                self.fire_extinguisher_error = fire_ext.get(
                    "bot_err", self.fire_extinguisher_error
                )
            laser = device.get("laser")
            if isinstance(laser, dict):
                self.laser_power = laser.get("power", self.laser_power)

        return old_data != f"{self.__dict__}"

    @property
    def task_type_name(self) -> str | None:
        if self.task_type is None:
            return None
        return LASER_TASK_TYPES.get(self.task_type, "unknown")

    @property
    def fire_extinguisher_problem(self) -> bool | None:
        """True when the extinguisher reports an error or is no longer connected."""
        if self.fire_extinguisher_connected is None:
            return None
        return (
            not self.fire_extinguisher_connected
            or (self.fire_extinguisher_error or 0) != 0
        )


class Extruder:
    _active_nozzle_index: int
    _active_nozzle: str | None

    def __init__(self, client):
        self._client = client
        self._active_nozzle_index = 0
        self._active_nozzle = None

    def print_update(self, data):
        # Handle ext_tool update
        old_data = f"{self.__dict__}"

        extruder_state = data.get("device", {}).get("extruder", {}).get("state")
        if extruder_state is not None:
            self._active_nozzle_index = (extruder_state >> 4) & 0xF
            # Index is 15 while switching nozzles (#1815), keep the last known side.
            if self._active_nozzle_index in (0, 1):
                self._active_nozzle = (
                    "right" if self._active_nozzle_index == 0 else "left"
                )

        return old_data != f"{self.__dict__}"

    @property
    def active_nozzle_index(self):
        return self._active_nozzle_index

    @property
    def active_nozzle(self) -> str | None:
        return self._active_nozzle


class FilamentTrackSwitch:
    """Filament Track Switch routing two AMS inputs to either extruder."""

    def __init__(self, client):
        self._client = client
        self.installed = False
        self.inputs = [-1, -1]
        self.outputs = [-1, -1]

    def print_update(self, data) -> bool:
        old_data = f"{self.__dict__}"

        # "fila_switch": {
        #   "in": [32768, 2],  // tray loaded at each input, encoded like extruder snow; -1 when empty
        #   "out": [1, 0],     // extruder each input feeds
        #   ...
        # }
        device_data = data.get("device", {})
        if "fila_switch" in device_data:
            fila_switch = device_data["fila_switch"] or {}
            self.installed = bool(fila_switch)
            self.inputs = fila_switch.get("in", self.inputs)
            self.outputs = fila_switch.get("out", self.outputs)

        return old_data != f"{self.__dict__}"

    def input_nozzle(self, index: int) -> str | None:
        if self.inputs[index] < 0:
            return "empty"
        return NOZZLE_SIDES.get(self.outputs[index])

    def input_tray(self, index: int) -> tuple[int, int] | None:
        """Return the (ams index, tray index) loaded at an input."""
        if self.inputs[index] < 0:
            return None
        return self.inputs[index] >> 8, self.inputs[index] & 0xFF

    def ams_nozzle(self, ams_index: int) -> str | None:
        """Return the nozzle an AMS is routed to, if its filament is at an input."""
        for index in range(len(self.inputs)):
            location = self.input_tray(index)
            if location is not None and location[0] == ams_index:
                return self.input_nozzle(index)
        return None
