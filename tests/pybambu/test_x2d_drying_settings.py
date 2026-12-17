"""AMS drying settings on the X2D, issue #2512."""

import copy
import json
from pathlib import Path
from unittest.mock import MagicMock

from pybambu.const import Features, Printers
from pybambu.models import AMSList, Device, ExternalSpool, Extruder

FIXTURE = Path(__file__).resolve().parent / "X2D.json"


def x2d_push() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))["push_ams_ht_left"]


def test_x2d_supports_ams_drying_settings():
    client = MagicMock()
    client._device_type = Printers.X2D
    device = Device(client)
    device.info.device_type = Printers.X2D
    device.info.sw_ver = "01.03.00.00"
    assert device.supports_feature(Features.AMS_DRYING_SETTINGS)


def test_x2d_reports_drying_settings_for_both_ams_units():
    client = MagicMock()
    client.slicer_settings.custom_filaments = {}
    device = client._device
    device.extruder = Extruder(client)
    device.ams = ams = AMSList(client)
    device.external_spool = [ExternalSpool(client, 0), ExternalSpool(client, 1)]
    device.supports_feature.side_effect = lambda feature: feature == Features.AMS

    def update(data: dict) -> None:
        # Same order as Device.print_update.
        device.extruder.print_update(data)
        ams.print_update(data)

    data = x2d_push()
    update(data)

    # The capture is idle: the printer sends -1, which reads as no setting.
    for index in (0, 128):
        assert ams.data[index].drying_temperature == 0
        assert ams.data[index].drying_duration == 0

    # The AMS 2 Pro values are from an MQTT capture on 01.03.00.00 after a 55 °C / 8 h start;
    # the AMS HT run was 50 °C / 12 h.
    drying = copy.deepcopy(data)
    settings = {
        "0": {"dry_duration": 8, "dry_filament": "", "dry_temperature": 55},
        "128": {"dry_duration": 12, "dry_filament": "", "dry_temperature": 50},
    }
    for unit in drying["ams"]["ams"]:
        unit["dry_setting"] = settings[unit["id"]]
    update(drying)

    assert ams.data[0].drying_temperature == 55
    assert ams.data[0].drying_duration == 8
    assert ams.data[128].drying_temperature == 50
    assert ams.data[128].drying_duration == 12
