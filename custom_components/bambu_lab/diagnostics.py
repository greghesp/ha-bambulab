"""Diagnostics support for Bambu Lab integration."""

from __future__ import annotations

from datetime import datetime
from functools import partial
from ipaddress import IPv4Address
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import (
    DOMAIN,
    ENTRY_TYPE,
    ENTRY_TYPE_FILAMENT_INVENTORY,
    ENTRY_TYPE_MAKERWORLD,
    FILAMENT_INVENTORY_DATA,
    MAKERWORLD_DATA,
)
from .coordinator import BambuDataUpdateCoordinator
from .pybambu.commands import GET_VERSION, PUSH_ALL
from .pybambu.const import Features
from .pybambu.utils import async_wait_until

# How long to wait for the printer to answer the refresh requested when diagnostics are downloaded.
DIAGNOSTICS_REFRESH_TIMEOUT = 5

TO_REDACT = [
    "access_code",
    "auth_token",
    "email",
    "ip",
    "mac",
    "serial",
    "sn",
    "title",
    "username",
    "cover",
    "deviceId",
    "modelId",
]


def _mask_middle(value: str, prefix: int, suffix: int) -> str:
    if len(value) <= prefix + suffix:
        return "*" * len(value)
    return value[:prefix] + "*" * (len(value) - prefix - suffix) + value[-suffix:]


def _mask_ip_address(value: str) -> str:
    if not value:
        return value
    try:
        return f"*.*.*.{IPv4Address(value).packed[-1]}"
    except ValueError:
        return async_redact_data({"value": value}, ("value",))["value"]


PARTIAL_REDACTION = {
    "tag_uid": partial(_mask_middle, prefix=4, suffix=4),
    "tray_uuid": partial(_mask_middle, prefix=6, suffix=6),
    "rfid": partial(_mask_middle, prefix=4, suffix=4),
    "RFID": partial(_mask_middle, prefix=4, suffix=4),
    "_ip_address": _mask_ip_address,
}


def redact_diagnostics(data: Any) -> Any:
    """Apply full and partial redaction to diagnostic data."""

    def mask_partial(value: Any) -> None:
        if isinstance(value, list):
            for item in value:
                mask_partial(item)
        elif isinstance(value, dict):
            for key, item in value.items():
                if key not in PARTIAL_REDACTION:
                    mask_partial(item)
                elif isinstance(item, str):
                    value[key] = PARTIAL_REDACTION[key](item)

    redacted = async_redact_data(data, TO_REDACT)
    mask_partial(redacted)
    return redacted


def serialize_pybambu_object(obj: Any) -> Any:
    """Recursively serialize pybambu objects to JSON-serializable format."""

    if obj is None:
        return None

    # Handle basic types
    if isinstance(obj, (str, int, float, bool)):
        return obj

    # Handle datetime objects
    if isinstance(obj, datetime):
        return obj.isoformat()

    # Handle lists
    if isinstance(obj, list):
        return [serialize_pybambu_object(item) for item in obj]

    # Handle dictionaries
    if isinstance(obj, dict):
        return {str(key): serialize_pybambu_object(value) for key, value in obj.items()}

    # Handle binary data types
    if isinstance(obj, (bytes, bytearray)):
        return {"type": "binary_data", "size_bytes": len(obj)}

    # Handle pybambu objects (classes with __dict__)
    if hasattr(obj, "__dict__"):
        result = {}

        # Include all attributes from __dict__
        for key, value in obj.__dict__.items():
            # Skip client references, binary data, and MQTT data that's captured separately
            if key not in ["_client", "_bytes", "push_all_data", "get_version_data"]:
                try:
                    if isinstance(value, (bytes, bytearray)):
                        result[key] = {"type": "binary_data", "size_bytes": len(value)}
                    else:
                        serialized_value = serialize_pybambu_object(value)
                        if serialized_value is not None:
                            result[key] = serialized_value
                except Exception:
                    # If serialization fails, just skip this attribute
                    pass

        return result

    # Handle other objects
    try:
        return str(obj)
    except Exception:
        return None


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return comprehensive diagnostics for a config entry.

    This includes:
    - Configuration entry data (redacted)
    - Raw MQTT data (push_all and get_version) (redacted)
    - Class member state from pybambu objects (redacted)
    - Feature support information
    """

    entry_type = (getattr(entry, "data", None) or {}).get(ENTRY_TYPE)
    if entry_type == ENTRY_TYPE_MAKERWORLD:
        coordinator = (hass.data.get(MAKERWORLD_DATA) or {}).get(entry.entry_id)
        return redact_diagnostics(
            {
                "config_entry": entry.as_dict(),
                "profile": serialize_pybambu_object(
                    coordinator.data if coordinator is not None else None
                ),
            }
        )
    if entry_type == ENTRY_TYPE_FILAMENT_INVENTORY:
        coordinator = (hass.data.get(FILAMENT_INVENTORY_DATA) or {}).get(entry.entry_id)
        return redact_diagnostics(
            {
                "config_entry": entry.as_dict(),
                "inventory": serialize_pybambu_object(
                    coordinator.inventory if coordinator is not None else None
                ),
            }
        )

    coordinator: BambuDataUpdateCoordinator = (hass.data.get(DOMAIN) or {}).get(
        entry.entry_id
    )
    if coordinator is None:
        return redact_diagnostics({"config_entry": entry.as_dict()})

    # Must convert this to a dict for redaction to work correctly. Redaction leaves empty values as empty so we know if a value was present or not.
    entry = coordinator.config_entry.as_dict()

    # Get the device object
    device = coordinator.get_model()

    previous_push_all = device.push_all_data
    previous_version = device.get_version_data
    coordinator.client.publish(PUSH_ALL)
    coordinator.client.publish(GET_VERSION)

    # The responses arrive asynchronously over MQTT. Without waiting for them the report
    # holds the previous payload, or none at all if this is the first request.
    if device.info.online:
        await async_wait_until(
            lambda: (
                device.push_all_data is not previous_push_all
                and device.get_version_data is not previous_version
            ),
            timeout=DIAGNOSTICS_REFRESH_TIMEOUT,
        )

    # Serialize the entire device state
    try:
        device_state = serialize_pybambu_object(device)
    except Exception as e:
        device_state = {"error": f"Exception during serialization: {str(e)}"}

    # Get feature support information
    feature_support = {}
    if device:
        for feature in Features:
            try:
                feature_support[feature.name] = device.supports_feature(feature)
            except Exception:
                pass

    return redact_diagnostics(
        {
            "config_entry": entry,
            "pushall": {"print": coordinator.data.push_all_data},
            "get_version": {"info": coordinator.data.get_version_data},
            "device_state": device_state,
            "feature_support": feature_support,
        }
    )
