"""Tests for diagnostics redaction."""

import asyncio
import copy
from types import SimpleNamespace
from unittest.mock import MagicMock

from custom_components.bambu_lab.const import DOMAIN
from custom_components.bambu_lab.diagnostics import (
    async_get_config_entry_diagnostics,
    redact_diagnostics,
)


def test_partial_redaction_is_recursive_and_does_not_mutate_input():
    data = {
        "trays": [
            {
                "tag_uid": "ABCD123456007890",
                "tray_uuid": "ABCDEF0123456789ABCDEF0123456789",
                "tray_type": "PLA",
            }
        ],
        "access_code": "secret",
        "network": {
            "info": [
                {"ip": 3232235777, "mac": "02:00:00:00:00:01"},
                {"ip": "192.0.2.1"},
            ]
        },
    }
    original = copy.deepcopy(data)

    result = redact_diagnostics(data)

    assert result["trays"][0] == {
        "tag_uid": "ABCD********7890",
        "tray_uuid": "ABCDEF********************456789",
        "tray_type": "PLA",
    }
    assert result["access_code"] != "secret"
    assert result["network"]["info"][0]["ip"] == result["access_code"]
    assert result["network"]["info"][0]["mac"] == result["access_code"]
    assert result["network"]["info"][1]["ip"] == result["access_code"]
    assert data == original


def test_partial_redaction_short_empty_and_none_values():
    data = {
        "values": [
            {"tag_uid": "abc", "tray_uuid": ""},
            {"tag_uid": None, "tray_uuid": None},
            {"tag_uid": "abcdefgh", "tray_uuid": "abcdefghijkl"},
        ]
    }

    result = redact_diagnostics(data)["values"]

    assert result[0] == {"tag_uid": "***", "tray_uuid": ""}
    assert result[1]["tag_uid"] is None
    assert result[1]["tray_uuid"] is None
    assert result[2] == {"tag_uid": "********", "tray_uuid": "************"}


def test_ip_address_masks_first_three_octets():
    data = {
        "info": [
            {"_ip_address": "192.0.2.169"},
            {"_ip_address": "printer.local"},
            {"_ip_address": ""},
            {"_ip_address": None},
        ]
    }

    result = redact_diagnostics(data)["info"]

    assert result[0]["_ip_address"] == "*.*.*.169"
    assert result[1]["_ip_address"] != "printer.local"
    assert result[2]["_ip_address"] == ""
    assert result[3]["_ip_address"] is None


def test_downloaded_diagnostics_masks_raw_and_serialized_tray_data():
    tag_uid = "ABCD123456007890"
    tray_uuid = "ABCDEF0123456789ABCDEF0123456789"
    tray = {"tag_uid": tag_uid, "tray_uuid": tray_uuid}
    device = SimpleNamespace(
        push_all_data={"ams": {"tray": [tray]}},
        get_version_data={"serial": "test-serial"},
        info=SimpleNamespace(online=False, _ip_address="192.0.2.169"),
        tray=SimpleNamespace(**tray),
        supports_feature=lambda feature: False,
    )
    coordinator = MagicMock()
    coordinator.config_entry.as_dict.return_value = {"access_code": "secret"}
    coordinator.get_model.return_value = device
    coordinator.data = device
    hass = SimpleNamespace(data={DOMAIN: {"entry-id": coordinator}})
    entry = SimpleNamespace(entry_id="entry-id")

    result = asyncio.run(async_get_config_entry_diagnostics(hass, entry))

    for masked in (
        result["pushall"]["print"]["ams"]["tray"][0],
        result["device_state"]["tray"],
    ):
        assert masked["tag_uid"] == "ABCD********7890"
        assert masked["tray_uuid"] == "ABCDEF********************456789"
    assert result["get_version"]["info"]["serial"] != "test-serial"
    assert result["config_entry"]["access_code"] != "secret"
    assert result["device_state"]["info"]["_ip_address"] == "*.*.*.169"
    assert device.push_all_data["ams"]["tray"][0] == tray
    assert device.tray.tag_uid == tag_uid
