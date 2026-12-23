"""Bambu Lab R1 laser, read-only support (#2552).

Driven by R1.json: idle, calibration and mid-job reports from one R1 on firmware
01.01.01.00 over local MQTT, captured and redacted by the issue reporter.
"""

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from pybambu.const import Features, Printers
from pybambu.models import Device
from pybambu.utils import get_printer_type

FIXTURE = json.loads((Path(__file__).parent / "R1.json").read_text(encoding="utf-8"))


def make_device(model=Printers.R1, status=None):
    client = MagicMock()
    client._device_type = model
    client.slicer_settings.custom_filaments = {}
    device = Device(client)
    client._device = device
    device.info_update(FIXTURE["get_version"])
    if status is not None:
        device.print_update(FIXTURE[status])
    return device


def test_detected_by_product_name():
    modules = FIXTURE["get_version"]["module"]
    assert get_printer_type(modules, "unknown") == Printers.R1


def test_get_version_sets_the_model_and_firmware():
    device = make_device(model="unknown", status="push_idle")
    assert device.info.device_type == Printers.R1
    assert device.info.sw_ver == "01.01.01.00"
    assert device.is_laser_engraver
    assert device.has_full_printer_data


@pytest.mark.parametrize("feature", list(Features))
def test_no_printer_feature_applies(feature):
    device = make_device(status="push_idle")
    assert device.supports_feature(feature) is False


def test_idle_values():
    device = make_device(status="push_idle")
    laser = device.laser

    assert device.print_job.gcode_state == "IDLE"
    assert laser.task_type_name == "idle"
    assert laser.exhaust_fan_speed == 0
    assert laser.water_cooling_state == 1
    assert laser.water_temperature == pytest.approx(9.63, abs=0.01)
    assert laser.water_flow_rate == 0
    assert laser.water_level == 0
    assert laser.fire_extinguisher_connected is True
    assert laser.fire_extinguisher_error == 0
    assert laser.fire_extinguisher_problem is False
    assert laser.laser_power == 55
    # The idle report has no 2D block.
    assert laser.stage_progress is None
    assert laser.stage_remaining_time is None
    assert device.processing_2d.material is None


def test_mid_job_values():
    device = make_device(status="push_laser_job_running")
    laser = device.laser

    assert device.print_job.gcode_state == "RUNNING"
    assert device.print_job.print_percentage == 56
    assert device.print_job.remaining_time == 11
    assert device.print_job.task_name == "sample_job"
    assert device.print_job.print_type == "cloud"
    assert laser.task_type_name == "laser_job"
    assert laser.stage_progress == 55
    assert laser.stage_remaining_time == 682
    assert device.processing_2d.material == "3mm Basswood Plywood"
    assert device.processing_2d.check_in_required is False
    assert laser.exhaust_fan_speed == 1600
    assert laser.water_cooling_state == 2
    assert laser.water_temperature == pytest.approx(16.23, abs=0.01)
    assert laser.water_flow_rate == 1997
    assert laser.fire_extinguisher_connected is True
    assert laser.fire_extinguisher_problem is False


def test_calibration_task_type():
    device = make_device(status="push_calibration_running")
    assert device.laser.task_type_name == "calibration"
    assert device.print_job.print_type == "system"


def test_fire_extinguisher_flags():
    device = make_device(status="push_idle")

    device.print_update({"device": {"fire_ext": {"bot_err": 3}}})
    assert device.laser.fire_extinguisher_problem is True

    device.print_update({"device": {"fire_ext": {"bot_err": 0, "connect_flag": 0}}})
    assert device.laser.fire_extinguisher_connected is False
    assert device.laser.fire_extinguisher_problem is True


def test_unseen_task_type_is_unknown():
    device = make_device(status="push_idle")
    device.print_update({"task_info": {"task_type": 5}})
    assert device.laser.task_type_name == "unknown"


def test_no_missing_sd_card_event():
    device = make_device(status="push_idle")
    assert device.home_flag.sdcard_status == "not_applicable"
    events = [call.args[0] for call in device._client.callback.call_args_list]
    assert "event_printer_missing_sdcard" not in events


def test_printers_dont_read_laser_fields():
    # The same report on a printer leaves the laser status untouched.
    client = MagicMock()
    client._device_type = Printers.H2D
    client.slicer_settings.custom_filaments = {}
    device = Device(client)
    client._device = device
    device.info.device_type = Printers.H2D
    device.print_update(FIXTURE["push_laser_job_running"])
    assert not device.is_laser_engraver
    assert device.laser.exhaust_fan_speed is None
    assert device.laser.task_type is None
