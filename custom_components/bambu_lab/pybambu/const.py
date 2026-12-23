import json
import logging
from enum import (
    IntEnum,
    StrEnum,
)
from pathlib import Path

LOGGER = logging.getLogger(__package__)


class Printers(StrEnum):
    A1 = "A1"
    A1MINI = "A1MINI"
    A2L = "A2L"
    P1P = "P1P"
    P1S = "P1S"
    P2S = "P2S"
    P3C = "P3C"
    H2C = "H2C"
    H3C = "H3C"
    H2D = "H2D"
    H2DPRO = "H2DPRO"
    H2S = "H2S"
    X2D = "X2D"
    X1E = "X1E"
    X1C = "X1C"
    X1 = "X1"
    R1 = "R1"


# Laser engravers/cutters. They share the printers' MQTT protocol, but none of the
# FDM features apply and the integration only reads their status (#2552).
LASER_ENGRAVERS = frozenset({Printers.R1})

# print.task_info.task_type on the R1, from captures for #2552. 7 was only seen while
# idle, before any job or calibration had run since boot.
LASER_TASK_TYPES = {
    2: "laser_job",
    7: "idle",
    9: "calibration",
}
LASER_TASK_TYPE_OPTIONS = [*LASER_TASK_TYPES.values(), "unknown"]


# Printers that use file:///sdcard/ URL format for print jobs.
# All other printers default to ftp:/// format.
LEGACY_SDCARD_PRINTERS = [
    Printers.X1,
    Printers.X1C,
    Printers.X1E,
    Printers.P1P,
    Printers.P1S,
    Printers.A1,
    Printers.A1MINI,
]

# Printers with the Swaptek tool changer, and how many PrintTools their rack holds.
SWAPTEK_TOOL_COUNT = {
    Printers.H3C: 9,
    Printers.P3C: 7,
}


class Features(IntEnum):
    AUX_FAN = (1,)
    CHAMBER_FAN = (2,)
    CHAMBER_TEMPERATURE = (3,)
    K_VALUE = (4,)
    AMS = (5,)  # Supports either AMS or AMS Lite
    AMS_DRYING = (6,)
    AMS_FILAMENT_REMAINING = (7,)
    AMS_HUMIDITY = (8,)
    AMS_READ_RFID_COMMAND = (9,)
    AMS_SWITCH_COMMAND = (10,)
    AMS_TEMPERATURE = (11,)
    CAMERA_RTSP = (12,)
    CAMERA_IMAGE = (13,)
    DOOR_SENSOR = (14,)
    PROMPT_SOUND = (15,)
    CHAMBER_LIGHT_2 = (16,)
    DUAL_NOZZLES = (17,)
    EXTRUDER_TOOL = (18,)
    FIRE_ALARM_BUZZER = (19,)
    HEATBED_LIGHT = (20,)
    HYBRID_MODE_BLOCKS_CONTROL = (21,)
    MQTT_ENCRYPTION_FIRMWARE = (22,)
    AIRDUCT_MODE = (23,)
    SUPPORTS_EARLY_FTP_DOWNLOAD = (24,)
    SECONDARY_AUX_FAN = (25,)
    HOTEND_RACK = (26,)
    ACTIVE_CHAMBER_HEATER = (27,)
    AMS_DRYING_SETTINGS = (28,)
    TOP_COVER_SENSOR = (29,)
    AMS_REMOTE_DRYING = (30,)
    SWAPPED_AUX_FAN = (31,)


class FansEnum(IntEnum):
    PART_COOLING = (1,)
    AUXILIARY = (2,)
    CHAMBER = (3,)
    HEATBREAK = (4,)
    SECONDARY_AUXILIARY = (5,)
    AMS3H_CHAMBER = (6,)


class TempEnum(IntEnum):
    HEATBED = (1,)
    NOZZLE = (2,)
    CHAMBER = 3


CURRENT_STAGE_IDS = {
    "default": "unknown",
    0: "printing",
    1: "auto_bed_leveling",
    2: "heatbed_preheating",
    3: "sweeping_xy_mech_mode",  # Vibration compensation
    4: "changing_filament",
    5: "m400_pause",
    6: "paused_filament_runout",
    7: "heating_hotend",
    8: "calibrating_extrusion",
    9: "scanning_bed_surface",
    10: "inspecting_first_layer",
    11: "identifying_build_plate_type",
    12: "calibrating_micro_lidar",  # DUPLICATED?
    13: "homing_toolhead",
    14: "cleaning_nozzle_tip",
    15: "checking_extruder_temperature",
    16: "paused_user",
    17: "paused_front_cover_falling",
    18: "calibrating_micro_lidar",  # DUPLICATED?
    19: "calibrating_extrusion_flow",
    20: "paused_nozzle_temperature_malfunction",
    21: "paused_heat_bed_temperature_malfunction",
    22: "filament_unloading",
    23: "paused_skipped_step",
    24: "filament_loading",
    25: "calibrating_motor_noise",
    26: "paused_ams_lost",
    27: "paused_low_fan_speed_heat_break",
    28: "paused_chamber_temperature_control_error",
    29: "cooling_chamber",
    30: "paused_user_gcode",
    31: "motor_noise_showoff",
    32: "paused_nozzle_filament_covered_detected",
    33: "paused_cutter_error",
    34: "paused_first_layer_error",
    35: "paused_nozzle_clog",
    36: "check_absolute_accuracy_before_calibration",
    37: "absolute_accuracy_calibration",
    38: "check_absolute_accuracy_after_calibration",
    39: "calibrate_nozzle_offset",
    40: "bed_level_high_temperature",
    41: "check_quick_release",
    42: "check_door_and_cover",
    43: "laser_calibration",
    44: "check_plaform",
    45: "check_birdeye_camera_position",
    46: "calibrate_birdeye_camera",
    47: "bed_level_phase_1",
    48: "bed_level_phase_2",
    49: "heating_chamber",
    50: "heated_bedcooling",
    51: "print_calibration_lines",
    52: "check_material",
    53: "calibrating_live_view_camera",
    54: "waiting_for_heatbed_temperature",
    55: "check_material_position",
    56: "calibrating_cutter_model_offset",
    57: "measuring_surface",
    58: "thermal_preconditioning",
    59: "homing_blade_holder",
    60: "calibrating_camera_offset",
    61: "calibrating_blade_holder_position",
    62: "hotend_pick_place_test",
    63: "waiting_chamber_temperature_equalize",
    64: "preparing_hotend",
    65: "calibrating_detection_nozzle_clumping",
    66: "purifying_chamber_air",
    67: "measuring_rotary_attachment",
    68: "moving_toolhead_above_purge_chute",
    69: "cooling_nozzle",
    70: "moving_toolhead_to_center_of_heatbed",
    71: "active_arc_fitting",
    72: "hotend_type_detection",
    73: "build_plate_alignment_detection",
    74: "heatbed_surface_foreign_object_detection",
    75: "heatbed_underside_foreign_object_detection",
    76: "pre_extrusion_before_printing",
    77: "preparing_ams",
    82: "heatbed_stabilizing",  # H3C: confirmed on-device as heatbed stabilization
    # X1 returns -1 for idle
    -1: "idle",  # DUPLICATED
    # P1 returns 255 for idle
    255: "idle",  # DUPLICATED
}

CURRENT_STAGE_OPTIONS = list(
    set(CURRENT_STAGE_IDS.values())
)  # Conversion to set first removes the duplicates

# print.ams_status: high byte is the main AMS state, low byte the sub-step.
# Values mirror BambuStudio's AmsStatusMain (DeviceCore/DevDefs.h).
AMS_STATUS_MAIN_IDLE = 0x00
AMS_STATUS_MAIN_FILAMENT_CHANGE = 0x01
# AMS_STATUS_MAIN_ASSIST: reported whenever an AMS filament is loaded in the extruder, printing or not
AMS_STATUS_MAIN_ASSIST = 0x03

AMS_STATUS_MAIN = {
    AMS_STATUS_MAIN_IDLE: "idle",
    AMS_STATUS_MAIN_FILAMENT_CHANGE: "changing_filament",
    0x02: "rfid_identifying",
    AMS_STATUS_MAIN_ASSIST: "filament_loaded",
    0x04: "calibration",
    0x07: "cold_pull",
    0x10: "self_check",
    0x20: "debug",
}

# Filament change sub-steps, as interpreted by BambuStudio's StatusPanel for an AMS load/unload.
# 0x09 is a "just wait" step and unknown sub-steps fall back to the generic "changing_filament".
AMS_FILAMENT_CHANGE_STEPS = {
    0x02: "heating_nozzle",
    0x03: "cutting_filament",
    0x04: "pulling_back_filament",
    0x05: "pushing_new_filament",
    0x06: "pushing_new_filament",
    0x07: "purging_old_filament",
    0x08: "checking_position",
    0x0B: "checking_position",
}

# print_error codes for "Please observe the nozzle. If the filament has been extruded, select 'Continue';
# if it is not, push the filament forward slightly, and then select 'Retry'." The printer waits here
# after an external spool load until it gets ams_control done (Continue) or resume (Retry).
# 07FF is the main (right) extruder, 07FE the deputy (left) one on dual-nozzle printers.
FILAMENT_LOAD_CONFIRMATION_ERRORS = frozenset({0x07FF8007, 0x07FE8007})

AMS_STATUS_OPTIONS = sorted(
    set(AMS_STATUS_MAIN.values())
    | set(AMS_FILAMENT_CHANGE_STEPS.values())
    | {"unknown"}
)

GCODE_STATE_OPTIONS = [
    "failed",
    "finish",
    "idle",
    "init",
    "offline",
    "pause",
    "prepare",
    "running",
    "slicing",
    "unknown",
]

SDCARD_STATUS = [
    "missing",
    "normal",
    "abnormal",
    "not_applicable",
]

SPEED_PROFILE = {1: "silent", 2: "standard", 3: "sport", 4: "ludicrous"}

AIRDUCT_MODES = {
    0: "cooling",
    1: "heating",
    2: "laser",
}

# Cameras the live view can show, by the id in ipcam.current_liveview / support_liveview_cams.
# Printers with a BirdsEye camera stream one of them at a time (Bambu Studio's LiveviewCameraType).
LIVEVIEW_CAMERAS = {
    4: "main",
    5: "birdseye",
}

NOZZLE_SIDES = {
    0: "right",
    1: "left",
}

AMS_CONNECTED_NOZZLES = NOZZLE_SIDES | {
    0xE: "track_switch",
}

PRINT_TYPE_OPTIONS = {"cloud", "local", "idle", "system", "unknown"}

# The AMS units built into the Swaptek printers, and how many slots they have. They report their
# humidity and temperature per zone. Their type is in bits 0-3 of the `info` in their status.
RACK_AMS_SLOT_COUNT = {
    "AMS 3H": 9,
    "AMS 3P": 7,
}

RACK_AMS_TYPES = {
    6: "AMS 3H",
    7: "AMS 3P",
}

# Their version modules. Other AMS units are named ams, ams_f1, n3f and n3s.
RACK_AMS_MODULES = {
    "n10a": "AMS 3H",
    "n11a": "AMS 3P",
}

# The AMS 3P is not listed: its dryer is a separate accessory.
AMS_DRYING_MODELS = ["AMS 2 Pro", "AMS HT", "AMS 3H"]

# AMS types (the low 4 bits of an AMS unit's `info`) that can always dry, as in Bambu
# Studio (DevAms::SupportDrying): 3 = AMS 2 Pro, 4 = AMS HT. A rack AMS (6 = AMS 3H,
# 7 = AMS 3P) dries in a zone that holds two slots, see AMSInstance.can_dry.
AMS_DRYING_TYPES = (3, 4)
RACK_AMS_DRYING_TYPES = (6,)
# The AMS 2 Pro dries up to 65 °C; the AMS HT and AMS 3H up to 85 °C (Bambu Studio's
# dryer specs).
AMS_2_PRO_TYPE = 3
AMS_2_PRO_MAX_DRYING_TEMPERATURE = 65
AMS_MAX_DRYING_TEMPERATURE = 85

# Why an AMS can't start drying now (`dry_sf_reason`), Bambu Studio's CannotDryReason.
AMS_DRYING_BLOCKED_REASONS = {
    0: "task_occupied",
    1: "insufficient_power",
    2: "ams_busy",
    3: "filament_at_ams_outlet",
    4: "initiating_drying",
    5: "not_supported_in_2d_mode",
    6: "drying_in_progress",
    7: "upgrading",
    8: "insufficient_power_need_plugin_power",
    9: "closing_drying",
    10: "filament_at_ams_outlet_manual_unload",
}

AMS_MODELS = ["AMS", "AMS Lite", "AMS 2 Pro", "AMS HT", "AMS 3H", "AMS 3P"]

# What a printer reports as the serial of an AMS it has not identified. These are not serials:
# any number of units, on any number of printers, can report them.
AMS_PLACEHOLDER_SERIALS = ("", "N/A")

AMS_MODELS_AND_EXTERNAL_SPOOL = [
    "AMS",
    "AMS Lite",
    "AMS 2 Pro",
    "AMS HT",
    "AMS 3H",
    "AMS 3P",
    "External Spool",
]


def load_dict(filename: str) -> dict:
    with open(filename) as f:
        return json.load(f)


FILAMENT_NAMES = load_dict(Path(__file__).with_name("filaments.json"))


def _load_integration_version() -> str:
    # The publish workflow stamps the release tag into manifest.json, so this
    # tracks the shipped version automatically. Dev checkouts report 0.0.0.
    try:
        return load_dict(Path(__file__).parent.parent / "manifest.json").get(
            "version", "unknown"
        )
    except Exception:
        return "unknown"


INTEGRATION_VERSION = _load_integration_version()

# Versioned so Bambu can rate limit or block one misbehaving release rather than
# every ha-bambulab install. Keep the 'ha-bambulab/' prefix stable.
USER_AGENT = f"ha-bambulab/v{INTEGRATION_VERSION}"

HMS_SEVERITY_LEVELS = {
    "default": "unknown",
    1: "fatal",
    2: "serious",
    3: "common",
    4: "info",
}

HMS_MODULES = {
    "default": "unknown",
    0x05: "mainboard",
    0x0C: "xcam",
    0x07: "ams",
    0x08: "toolhead",
    0x03: "mc",
}

# HMS codes the printer uses to report routine progress rather than a problem.
HMS_STATUS_CODES = frozenset(
    {
        "0C00_0300_0003_000B",  # Inspecting the first layer: please wait a moment.
    }
)


class Home_Flag_Values(IntEnum):
    X_AXIS = (0x00000001,)
    Y_AXIS = (0x00000002,)
    Z_AXIS = (0x00000004,)
    VOLTAGE220 = (0x00000008,)
    XCAM_AUTO_RECOVERY_STEP_LOSS = (0x00000010,)
    CAMERA_RECORDING = (0x00000020,)
    # Gap
    AMS_CALIBRATE_REMAINING = (0x00000080,)
    SD_CARD_PRESENT = (0x00000100,)
    SD_CARD_ABNORMAL = (0x00000200,)
    AMS_AUTO_SWITCH = (0x00000400,)
    # Gap
    XCAM_ALLOW_PROMPT_SOUND = (0x00020000,)
    WIRED_NETWORK = (0x00040000,)
    FILAMENT_TANGLE_DETECT_SUPPORTED = (0x00080000,)
    FILAMENT_TANGLE_DETECTED = (0x00100000,)
    SUPPORTS_MOTOR_CALIBRATION = (0x00200000,)
    # Gap
    DOOR_OPEN = (0x00800000,)
    # Gap
    INSTALLED_PLUS = (0x04000000,)
    SUPPORTED_PLUS = (0x08000000,)
    # Gap


class Print_Fun_Values(IntEnum):
    # {"print":{"fun":"3EC1AFFF9CFF"}} <- dev mode disabled
    # {"print":{"fun":"3EC18FFF9CFF"}} <- dev mode enabled
    MQTT_SIGNATURE_REQUIRED = 0x20000000


class Print_Fun2_Values(IntEnum):
    # "fun2" is a hex string of any length, numbered from the lowest bit, as in
    # Bambu Studio's DevUtil::get_flag_bits_no_border.
    # Bit 5: the firmware advertises remote AMS drying. Bambu Studio (is_support_remote_dry)
    # only offers it when set, but some printers (X1C) accept the command without it.
    REMOTE_DRYING = 0x00000020


class Print_Flag3_Values(IntEnum):
    # Set in full push_status/pushall frames by firmware that uses the newer
    # authorization control system (MQTT commands must be signed).
    AUTHORIZATION_CONTROL_ENABLED = 0x00000010
    AUTHORIZATION_CONTROL_SUPPORTED = 0x00010000


class Stat_Flag_Values(IntEnum):
    # Gap
    DOOR_OPEN = (0x00800000,)
    TOP_COVER_OPEN = (0x01000000,)
    # Gap


class BambuUrl(IntEnum):
    LOGIN = (1,)
    TFA_LOGIN = (2,)
    EMAIL_CODE = (3,)
    SMS_CODE = (4,)
    BIND = (5,)
    SLICER_SETTINGS = (6,)
    TASKS = (7,)
    PROJECTS = (8,)
    USERDETAIL = (9,)
    PREFERENCE = (10,)
    CSRF = (11,)
    USER_PROFILE = (12,)
    MY_PROFILE = (13,)
    POINT_BILL = (14,)
    BOOST_RIGHT = (15,)
    FILAMENTS = (16,)
    CASH_REDEEM = (17,)
    WALLET_SUMMARY = (18,)
    WALLET_INCOME = (19,)


BAMBU_URL = {
    BambuUrl.LOGIN: "https://api.bambulab.com/v1/user-service/user/login",
    BambuUrl.TFA_LOGIN: "https://bambulab.com/api/sign-in/tfa",
    BambuUrl.EMAIL_CODE: "https://api.bambulab.com/v1/user-service/user/sendemail/code",
    BambuUrl.SMS_CODE: "https://bambulab.cn/api/v1/user-service/user/sendsmscode",
    BambuUrl.BIND: "https://api.bambulab.com/v1/iot-service/api/user/bind",
    BambuUrl.SLICER_SETTINGS: "https://api.bambulab.com/v1/iot-service/api/slicer/setting?version=1.10.0.89&public=false",
    BambuUrl.TASKS: "https://api.bambulab.com/v1/user-service/my/tasks",
    BambuUrl.PROJECTS: "https://api.bambulab.com/v1/iot-service/api/user/project",
    BambuUrl.PREFERENCE: "https://api.bambulab.com/v1/design-user-service/my/preference",
    BambuUrl.CSRF: "https://bambulab.com/api/csrf",
    # The account's own MakerWorld profile - everything in one authenticated
    # response, including the points balance and boosts received.
    BambuUrl.MY_PROFILE: "https://api.bambulab.com/v1/design-user-service/my/profile",
    # Public creator profile, used as a fallback. Takes a trailing /<uid>.
    BambuUrl.USER_PROFILE: "https://api.bambulab.com/v1/user-service/user/profile",
    # MakerWorld points ledger. The totals in the response header are what we want,
    # so ask for the smallest possible page of transactions.
    BambuUrl.POINT_BILL: "https://api.bambulab.com/v1/point-service/point-bill/my?offset=0&limit=1&filter=all",
    BambuUrl.BOOST_RIGHT: "https://api.bambulab.com/v1/point-service/boost/boostingright",
    # What the account can currently redeem for money. Creator incentive
    # earnings arrive as exclusive points and are cashed out here, so this is
    # the payout side of that programme.
    BambuUrl.CASH_REDEEM: "https://api.bambulab.com/v1/point-service/cash-redeem/progress",
    BambuUrl.FILAMENTS: "https://api.bambulab.com/v1/design-user-service/my/filament/v2",
    BambuUrl.WALLET_SUMMARY: "https://api.bambulab.com/v1/wallet-service/summary",
    BambuUrl.WALLET_INCOME: "https://api.bambulab.com/v1/wallet-service/income/details?offset=0&limit=1",
}

# AMS tray `state` — see docs/merge-request-ams-tray-state.md
UNKNOWN_TRAY_LABEL = "?"

AMS_TRAY_STATE_LEGACY_MAX = 3


class AMSTrayStateFlags(IntEnum):
    SPOOL = (0x01,)
    METADATA = (0x02,)
    MOTION = (0x04,)
    STEADY = (0x08,)
    RFID = (0x10,)
