import asyncio
import copy
import functools
import gzip
import ipaddress
import json
import math
import os
import re
import socket
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import quote, urlparse, urlunparse

import requests
from bs4 import BeautifulSoup

from .commands import (
    PRINT_PROJECT_FILE_TEMPLATE,
    SEND_GCODE_TEMPLATE,
    UPGRADE_CONFIRM_TEMPLATE,
)
from .const import (
    AMS_TRAY_STATE_LEGACY_MAX,
    BAMBU_URL,
    CURRENT_STAGE_IDS,
    FILAMENT_NAMES,
    HMS_MODULES,
    HMS_SEVERITY_LEVELS,
    LEGACY_SDCARD_PRINTERS,
    LOGGER,
    SPEED_PROFILE,
    SWAPTEK_TOOL_COUNT,
    AMSTrayStateFlags,
    FansEnum,
    Printers,
    TempEnum,
)


def search(lst, predicate, default=None):
    """Search an array for a string"""
    if default is None:
        default = {}
    if lst is None:
        return default
    for item in lst:
        if predicate(item):
            return item
    return default


def normalize_service_target(data, allow_serial=False) -> dict:
    """Return a copy of service call data with a single device_id/entity_id as a string.

    A script's `target:` is validated with ensure_list, so these arrive as lists from YAML
    but as plain strings from the UI. Raises ValueError unless there is a target, and for more
    than one, because a service call acts on a single printer. With allow_serial, a serial
    is accepted in place of a target and matched against the printer's own serial.
    """
    normalized = dict(data)
    for key in ("device_id", "entity_id"):
        value = normalized.get(key)
        if not isinstance(value, (list, tuple)):
            continue
        if len(value) > 1:
            raise ValueError(
                f"only one {key} can be targeted at a time, got {len(value)}"
            )
        if value:
            normalized[key] = value[0]
        else:
            del normalized[key]
    if allow_serial:
        serial = normalized.get("serial")
        if isinstance(serial, str) and serial and "device_id" not in normalized:
            return normalized
    if "device_id" not in normalized and "entity_id" not in normalized:
        raise ValueError("no device_id or entity_id provided")
    return normalized


# AMS tray sensor unique IDs end in tray_<n>: 1-4 on 4-slot units, up to 9 on the AMS 3H and 7 on the AMS 3P.
_AMS_TRAY_UNIQUE_ID = re.compile(r"_tray_([1-9])$")


def ams_tray_number_from_unique_id(unique_id: str | None) -> int | None:
    """Return the 1-based AMS tray number from a tray sensor's unique ID, or None."""
    match = _AMS_TRAY_UNIQUE_ID.search(unique_id or "")
    return int(match.group(1)) if match else None


def build_print_project_file_command(device_type: Printers | str, data: dict) -> dict:
    """Build the MQTT project_file command for the print_project_file service.

    A filepath that already contains '//' is sent as-is. Otherwise the legacy printers
    take file:///sdcard/<path> and every other printer takes ftp:///<path>.

    Besides the bed_leveling / flow_cali booleans, the integer auto_bed_leveling and
    extrude_cali_flag fields are sent the way Bambu Studio does: newer printers such
    as the P2S decide from those and calibrate anyway when they are missing.
    """
    command = copy.deepcopy(PRINT_PROJECT_FILE_TEMPLATE)
    filepath = data.get("filepath")
    plate = data.get("plate", 1)
    bed_leveling = data.get("bed_leveling", False)
    flow_cali = data.get("flow_cali", False)
    use_ams = data.get("use_ams", False)

    if "//" in filepath:
        url = filepath
    elif device_type in LEGACY_SDCARD_PRINTERS:
        url = f"file:///sdcard/{filepath.lstrip('/')}"
    else:
        url = f"ftp:///{filepath.lstrip('/')}"

    command["print"]["param"] = f"Metadata/plate_{plate}.gcode"
    command["print"]["url"] = url
    command["print"]["timelapse"] = data.get("timelapse", False)
    command["print"]["bed_leveling"] = bed_leveling
    command["print"]["auto_bed_leveling"] = 1 if bed_leveling else 0
    command["print"]["flow_cali"] = flow_cali
    command["print"]["extrude_cali_flag"] = 1 if flow_cali else 0
    command["print"]["vibration_cali"] = data.get("vibration_cali", False)
    command["print"]["layer_inspect"] = data.get("layer_inspect", False)
    command["print"]["use_ams"] = use_ams
    if use_ams:
        command["print"]["ams_mapping"] = [
            int(x) for x in data.get("ams_mapping").split(",")
        ]
    command["print"]["subtask_name"] = os.path.basename(filepath)
    return command


HOST_LOOKUP_TIMEOUT = 3


async def async_resolve_ipv4(host: str) -> str:
    """Resolve a hostname to an IPv4 address, or return it unchanged if that isn't possible."""
    if not host:
        return host
    try:
        ipaddress.ip_address(host)
        return host
    except ValueError:
        pass

    try:
        addresses = await asyncio.wait_for(
            asyncio.get_running_loop().getaddrinfo(
                host, None, family=socket.AF_INET, type=socket.SOCK_STREAM
            ),
            HOST_LOOKUP_TIMEOUT,
        )
    except (OSError, UnicodeError) as err:
        # OSError covers failed lookups and the timeout. UnicodeError is a name that can't be encoded.
        LOGGER.debug(f"Could not resolve {host}: {type(err).__name__} {err}")
        return host
    return addresses[0][4][0] if addresses else host


def get_authenticated_rtsp_url(
    reported_url: str | bytes | bytearray | None,
    configured_host: str,
    access_code: str,
) -> str | None:
    """Build an authenticated RTSP URL, or None when LiveView is disabled."""
    if isinstance(reported_url, (bytes, bytearray)):
        # urlparse on bytes yields a bytes netloc, which the str handling below can't use.
        try:
            reported_url = bytes(reported_url).decode()
        except UnicodeDecodeError:
            return None
    if not reported_url or reported_url == "disable" or not access_code:
        return None

    parsed_url = urlparse(reported_url)
    if parsed_url.scheme not in ("rtsp", "rtsps") or not parsed_url.hostname:
        return None

    host = configured_host or parsed_url.hostname
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"

    try:
        port = parsed_url.port or 322
    except ValueError:
        return None

    credentials = f"bblp:{quote(access_code, safe='')}@"
    return urlunparse(parsed_url._replace(netloc=f"{credentials}{host}:{port}"))


def fan_percentage(speed):
    """Converts a fan speed to percentage.

    Bambu fans report a raw 0-15 PWM-step value. The user-facing
    setting moves in 10% increments, but the printer's reported
    instantaneous value naturally oscillates between adjacent raw
    integers when delivering an effective duty cycle (e.g. raw 2 and
    raw 3 both serve a target around 20%). math.ceil keeps the
    reported value pinned to the upper bucket so HA fan entities
    don't flip 10% <-> 20% on every push.
    """
    if not speed:
        return 0
    percentage = (int(speed) / 15) * 100
    return math.ceil(percentage / 10) * 10


def fan_percentage_to_gcode(fan: FansEnum, percentage: int):
    """Converts a fan speed percentage to the gcode command to set that"""
    if fan == FansEnum.PART_COOLING:
        fanString = "P1"
    elif fan == FansEnum.AUXILIARY:
        fanString = "P2"
    elif fan == FansEnum.CHAMBER:
        fanString = "P3"
    elif fan == FansEnum.SECONDARY_AUXILIARY:
        fanString = "P10"

    percentage = round(percentage / 10) * 10
    speed = math.ceil(255 * percentage / 100)
    # Deep copy the template - mutating the shared global corrupts concurrent callers.
    command = copy.deepcopy(SEND_GCODE_TEMPLATE)
    command["print"]["param"] = f"M106 {fanString} S{speed}\n"
    return command


def set_temperature_to_gcode(
    temp: TempEnum, temperature: int, device_type: Printers | str = ""
):
    """Converts a temperature to the gcode command to set that"""
    if temp == TempEnum.NOZZLE:
        tempCommand = "M104"
    elif temp == TempEnum.HEATBED:
        tempCommand = "M140"
    elif temp == TempEnum.CHAMBER:
        command = copy.deepcopy(SEND_GCODE_TEMPLATE)
        if device_type == Printers.X1E:
            # X1E has no airduct; M141 alone controls the chamber heater.
            command["print"]["param"] = f"M141 S{temperature}\n"
        elif temperature > 40:
            command["print"]["param"] = f"M145 P1\nM141 S{temperature}\n"
        else:
            command["print"]["param"] = f"M141 S{temperature}\nM145 P0\n"
        return command

    command = copy.deepcopy(SEND_GCODE_TEMPLATE)
    command["print"]["param"] = f"{tempCommand} S{temperature}\n"
    return command


def to_whole(number):
    if not number:
        return 0
    return round(number)


def get_filament_name(idx, custom_filaments: dict):
    """Converts a filament idx to a human-readable name"""
    if idx == "":
        return "Empty"
    result = FILAMENT_NAMES.get(idx, "unknown")
    if result == "unknown" and idx != "":
        custom = custom_filaments.get(idx, None)
        if custom is not None:
            result = custom.name
    return result


def get_ip_address_from_int(ip_int: int):
    packed_ip = ip_int.to_bytes(4, "little")
    return socket.inet_ntoa(packed_ip)


def get_speed_name(id):
    """Return the human-readable name for a speed id"""
    return SPEED_PROFILE.get(int(id), "standard")


def get_current_stage(id) -> str:
    """Return the human-readable description for a stage action"""
    return CURRENT_STAGE_IDS.get(int(id), "unknown")


def get_HMS_error_text(
    error_code: str, device_type: Printers | str, preferred_language: str
) -> str:
    """
    Return the human-readable description for an HMS error

    This returns the best available description for the HMS error. First preference
    is to return a string in the requested language; second preference is to return
    an error string tailored for the printer. An English message is better than
    'unknown' when there is no translation, and the error code identifies the affected
    part, so a message for a different printer should provide some clue as to the problem.

    :param error_code: The code to look up from the printer, optionally with underscores,
        e.g. '0300_0C00_0001_0004' or '03000C0000010004'.
    :param device_type: The type of the printer.
    :param preferred_language: The preferred language code, e.g. 'de', 'pt-BR'. This is not
        case-sensitive.
    """
    return _get_error_text("device_hms", error_code, device_type, preferred_language)


def get_print_error_text(
    error_code: str, device_type: Printers | str, preferred_language: str
) -> str:
    """
    Return the human-readable description for a print error

    This returns the best available desription for the error. First preference
    is to return a string in the requested language; second preference is to return
    an error string tailored for the printer. An English message is better than
    'unknown' when there is no translation, and the error code identifies the affected
    part, so a message for a different printer should provide some clue as to the problem.

    :param code: The code to look up from the printer, optionally with underscores, e.g.
        '0300_0C00' or '03000C0000'.
    :param device_type: The type of the printer.
    :param preferred_language: The preferred language code, e.g. 'de', 'pt-BR'. This is not
        case-sensitive.
    """
    return _get_error_text("device_error", error_code, device_type, preferred_language)


@functools.lru_cache(maxsize=8)
def _get_error_text(
    error_type: str,
    error_code: str,
    device_type: Printers | str,
    preferred_language: str,
) -> str:
    """
    Return the human-readable description for an error

    Picks the best available description for the error:
    - First, device-specific message
    - Then, default message (empty list)
    - Falls back to English if translation missing
    """
    LOGGER.debug(
        f"Looking up {error_type=} {error_code=} {device_type=} {preferred_language=}"
    )
    error_code = error_code.replace("_", "")

    # Candidate locale(s) in priority order
    locales = [preferred_language.lower()]
    if len(preferred_language) > 2:
        locales.append(preferred_language[:2].lower())
    if preferred_language.lower() != "en":
        locales.append("en")

    for locale_code in locales:
        error_data = _load_error_data(locale_code)
        code_entry = error_data.get(error_type, {}).get(error_code)
        if not code_entry:
            continue

        # Prefer an explicit model match regardless of JSON key ordering.
        for msg, models in code_entry.items():
            if str(device_type) in models:
                return msg
        for msg, models in code_entry.items():
            if not models:
                return msg

    return "unknown"


def _load_compressed_json(filename: str) -> dict:
    file_path = Path(__file__).parent / "hms_error_text" / filename
    if not file_path.exists():
        LOGGER.debug(f"No data for {filename=}")
        return {}

    with gzip.open(file_path, "rt", encoding="utf-8") as f:
        return json.load(f)


def _load_error_data(language: str) -> dict:
    return _load_compressed_json(f"hms_{language}.json.gz")


def get_HMS_severity(code: int) -> str:
    uint_code = code >> 16
    if code > 0 and uint_code in HMS_SEVERITY_LEVELS:
        return HMS_SEVERITY_LEVELS[uint_code]
    return HMS_SEVERITY_LEVELS["default"]


def get_HMS_module(attr: int) -> str:
    uint_attr = (attr >> 24) & 0xFF
    if attr > 0 and uint_attr in HMS_MODULES:
        return HMS_MODULES[uint_attr]
    return HMS_MODULES["default"]


def get_printer_type(modules, default):
    # Known possible values:
    #
    # A1/P1 printers are of the form:
    # {
    #     "name": "esp32",
    #     "project_name": "C11",
    #     "sw_ver": "01.07.23.47",
    #     "hw_ver": "AP04",
    #     "sn": "**REDACTED**",
    #     "flag": 0
    # },
    # P1P    = AP04 / C11
    # P1S    = AP04 / C12
    # A1Mini = AP05 / N1 or AP04 / N1 or AP07 / N1
    # A1     = AP05 / N2S
    #
    # P1S with newer firmare is different - esp32 product_name is now empty but ota product_name is distinct.
    # {
    #     "name": "ota",
    #     "sw_ver": "01.08.00.00",
    #     "hw_ver": "OTA",
    #     "loader_ver": "00.00.00.00",
    #     "sn": "**REDACTED**",
    #     "product_name": "Bambu Lab P1S",
    #     "visible": true,
    #     "flag": 0
    # },
    # {
    #     "name": "esp32",
    #     "sw_ver": "01.11.35.43",
    #     "hw_ver": "AP04",
    #     "loader_ver": "00.00.00.00",
    #     "sn": "**REDACTED**",
    #     "product_name": "",
    #     "visible": false,
    #     "flag": 0
    # },
    #
    # X1C printers are of the form:
    # {
    #     "hw_ver": "AP05",
    #     "name": "rv1126",
    #     "sn": "**REDACTED**",
    #     "sw_ver": "00.00.28.55"
    # },
    # X1C = AP05
    #
    # X1E printers are of the form:
    # {
    #     "flag": 0,
    #     "hw_ver": "AP02",
    #     "name": "ap",
    #     "sn": "**REDACTED**",
    #     "sw_ver": "00.00.32.14"
    # }
    # X1E = AP02

    # Data-driven mapping of reported product_name -> internal printer type code.
    product_map = {
        "Bambu Lab A1": "A1",
        "Bambu Lab A1 mini": "A1MINI",
        "Bambu Lab A2L": "A2L",
        "Bambu Lab P1P": "P1P",
        "Bambu Lab P1S": "P1S",
        "Bambu Lab P2S": "P2S",
        "Bambu Lab P3C": "P3C",
        "Bambu Lab H2C": "H2C",
        "Bambu Lab H3C": "H3C",
        "Bambu Lab H2D": "H2D",
        "Bambu Lab H2D Pro": "H2DPRO",
        "Bambu Lab H2S": "H2S",
        "Bambu Lab X2D": "X2D",
        "Bambu Lab R1": "R1",
    }

    for product_name, code in product_map.items():
        if search(
            modules, lambda x, name=product_name: x.get("product_name", "") == name
        ):
            return code

    # Keep a known Swaptek printer's identity when a partial reply omits product_name.
    # The H3C's AP05 board would otherwise be mistaken for an X1C.
    if default in SWAPTEK_TOOL_COUNT:
        return default

    # Legacy identification logic that became unreliable as they started to re-use hw_ver for different models.
    apNode = search(modules, lambda x: x.get("hw_ver", "").find("AP0") == 0)
    if len(apNode.keys()) > 1:
        hw_ver = apNode["hw_ver"]
        project_name = apNode.get("project_name", "")
        if hw_ver == "AP02":
            return "X1E"
        elif project_name == "N1":
            return "A1MINI"
        elif hw_ver == "AP04":
            if project_name == "C11":
                return "P1P"
            if project_name == "C12":
                return "P1S"
        elif hw_ver == "AP05":
            if project_name == "N2S":
                return "A1"
            if project_name == "":
                return "X1C"

    LOGGER.debug(f"UNKNOWN DEVICE: {modules}'")
    return default


def get_hw_version(modules, default):
    """Retrieve hardware version of printer"""
    apNode = search(modules, lambda x: x.get("hw_ver", "").find("AP0") == 0)
    if len(apNode.keys()) > 1:
        return apNode.get("hw_ver")
    return default


def get_sw_version(modules, default):
    """Retrieve software version of printer"""
    ota = search(modules, lambda x: x.get("name", "") == "ota")
    if len(ota.keys()) > 1:
        return ota.get("sw_ver") or default
    return default


def safe_int(part):
    """Safely convert a version string segment to an integer."""
    try:
        return int(part)
    except ValueError:
        # Extract leading digits for version parts like '0b1' or '1a2'
        match = re.match(r"^\d+", part)
        if match:
            return int(match.group(0))
        return 0


def compare_version(version_max, version_min):
    if version_max == "unknown":
        # Happens unavoidably during startup when we don't yet know the current printer firmware version.
        return False
    maxver = list(map(safe_int, version_max.split(".")))
    minver = list(map(safe_int, version_min.split(".")))

    # Returns 1 if max > min, -1 if max < min, 0 if equal
    return (maxver > minver) - (maxver < minver)


def get_end_time(remaining_time):
    """Calculate the end time of a print"""
    end_time = round_minute(datetime.now(UTC) + timedelta(minutes=remaining_time))
    return end_time


def round_minute(date: datetime, round_to: int = 1):
    """Round datetime object to minutes"""
    date = date.replace(second=0, microsecond=0)
    delta = date.minute % round_to
    return date.replace(minute=date.minute - delta)


def get_Url(url: str, region: str):
    urlstr = BAMBU_URL[url]
    if region == "China":
        urlstr = urlstr.replace(".com", ".cn")
    return urlstr


def get_upgrade_url(name: str):
    """Retrieve upgrade URL from BambuLab website, or None if it can't be found."""
    page_url = f"https://bambulab.com/en/support/firmware-download/{name}"
    try:
        response = requests.get(page_url, timeout=10)
    except requests.RequestException as e:
        LOGGER.warning(f"Failed to fetch firmware download page {page_url}: {e}")
        return None
    if response.status_code != 200:
        # Typically a 403 when Cloudflare blocks the request.
        LOGGER.warning(
            f"Firmware download page {page_url} returned HTTP {response.status_code}"
        )
        return None
    soup = BeautifulSoup(response.text, "html.parser")
    selector = soup.select_one(
        "#__next > div > div > div > "
        "div.portal-css-npiem8 > "
        "div.pageContent.MuiBox-root.portal-css-0 > "
        "div > div > div.portal-css-1v0qi56 > "
        "div.flex > div.detailContent > div > "
        "div > div.portal-css-kyyjle > div.top > "
        "div.versionContent > div > "
        "div.linkContent.pc > a:nth-child(2)"
    )
    if selector:
        return selector.get("href")
    return None


def upgrade_template(url: str) -> dict:
    """Template for firmware upgrade"""
    pattern = (
        r"offline\/([\w-]+)\/([\d\.]+)\/([\w]+)\/"
        r"offline-([\w\-\.]+)\.zip"
    )
    match = re.search(pattern, url)
    if match is None:
        LOGGER.warning(f"Could not parse firmware url: {url}")
        return None

    model, version, hash, stamp = match.groups()
    # Deep copy the template - a shallow copy shares the nested 'upgrade' dict, so the
    # first call would bake its URL into the global and later calls would resend it.
    template = copy.deepcopy(UPGRADE_CONFIRM_TEMPLATE)
    template["upgrade"]["url"] = template["upgrade"]["url"].format(
        model=model, version=version, hash=hash, stamp=stamp
    )
    template["upgrade"]["version"] = version
    return template


def _apply_rewrite(text, rewrite):
    """Hand decoded JSON text to the rewrite, falling back to the text when it declines."""
    if rewrite is None:
        return text
    rewritten = rewrite(text)
    return text if rewritten is None else rewritten


def safe_json_loads(raw_bytes, rewrite=None):
    # 1. Try proper UTF-8 first (JSON spec default)
    try:
        return json.loads(_apply_rewrite(raw_bytes.decode("utf-8"), rewrite))
    except UnicodeDecodeError, json.JSONDecodeError:
        pass

    # 2. Latin-1 fallback: preserves bytes exactly
    try:
        text = raw_bytes.decode("latin-1")
        return json.loads(_apply_rewrite(text, rewrite))
    except Exception as e:
        LOGGER.error(f"Failed to decode JSON payload: '{text}'")
        LOGGER.error(f"Exception. Type: {type(e)} Args: {e}")
        raise


@functools.lru_cache(maxsize=8)
def get_wiki_url_for_hms_error(hms_code: str, device_type: Printers):

    default_url = "https://wiki.bambulab.com/en/hms/home"
    error_code = hms_code.replace("_", "")
    wiki_data = _load_compressed_json("wiki_links.json.gz")
    code_entry = wiki_data.get(error_code)
    if not code_entry:
        return default_url

    # Pick message matching device_type or default (empty list)
    for wiki_path, models in code_entry.items():
        if str(device_type) in models:
            return f"https://wiki.bambulab.com{wiki_path}"
        if not models:
            default_url = f"https://wiki.bambulab.com{wiki_path}"

    return default_url


def ams_tray_spool_loaded(state):
    """Return True when a spool is in the slot and the tray is not loading / scanning."""
    if not (state & AMSTrayStateFlags.SPOOL):
        return False
    if state <= AMS_TRAY_STATE_LEGACY_MAX:
        return state == AMS_TRAY_STATE_LEGACY_MAX
    return bool(state & AMSTrayStateFlags.STEADY)


async def async_wait_until(condition, timeout: float, interval: float = 0.1) -> bool:
    """Poll condition until it is true. Returns False if timeout seconds pass first."""
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(interval)
    return True
