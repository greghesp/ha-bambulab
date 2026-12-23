"""Bambu Lab R1 laser entities (#2552): read-only, from the R1.json captures."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

pytest.importorskip("homeassistant")

from custom_components.bambu_lab import (
    button,
    fan,
    image,
    light,
    number,
    select,
    switch,
    update,
)
from custom_components.bambu_lab.const import DOMAIN
from custom_components.bambu_lab.coordinator import BambuDataUpdateCoordinator
from custom_components.bambu_lab.definitions import (
    PRINTER_BINARY_SENSORS,
    PRINTER_SENSORS,
    VIRTUAL_TRAY_BINARY_SENSORS,
    VIRTUAL_TRAY_SENSORS,
)
from custom_components.bambu_lab.pybambu.const import Printers
from custom_components.bambu_lab.pybambu.models import Device

PYBAMBU_TESTS = Path(__file__).parent / "pybambu"
R1 = json.loads((PYBAMBU_TESTS / "R1.json").read_text(encoding="utf-8"))
P1P = json.loads((PYBAMBU_TESTS / "P1P.json").read_text(encoding="utf-8"))

SENSORS = {d.key: d for d in PRINTER_SENSORS}
BINARY_SENSORS = {d.key: d for d in PRINTER_BINARY_SENSORS}

LASER_SENSOR_KEYS = {
    "laser_task_type",
    "laser_stage_progress",
    "laser_stage_remaining_time",
    "laser_exhaust_fan",
    "water_cooling_state",
    "water_temperature",
    "water_flow_rate",
    "water_level",
    "laser_power_rating",
}
LASER_BINARY_SENSOR_KEYS = {"fire_extinguisher_connected", "fire_extinguisher_problem"}


def _coordinator(model, get_version, status=None):
    client = MagicMock()
    client._device_type = model
    client.slicer_settings.custom_filaments = {}
    device = Device(client)
    client._device = device
    device.info_update(get_version)
    if status is not None:
        device.print_update(status)
    device.info.online = True
    coordinator = MagicMock()
    coordinator.client = client
    coordinator.get_model.return_value = device
    coordinator.config_entry.options = {}
    coordinator.get_option_enabled.return_value = False
    return coordinator


def _r1(status="push_idle"):
    return _coordinator(Printers.R1, R1["get_version"], R1[status])


def _existing(descriptions, coordinator):
    return {d.key for d in descriptions if d.exists_fn(coordinator)}


def _value(key, coordinator):
    return SENSORS[key].value_fn(SimpleNamespace(coordinator=coordinator))


def _is_on(key, coordinator):
    return BINARY_SENSORS[key].is_on_fn(SimpleNamespace(coordinator=coordinator))


def test_r1_entity_set():
    coordinator = _r1()
    assert _existing(PRINTER_SENSORS, coordinator) == LASER_SENSOR_KEYS | {
        "mqtt_mode",
        "wifi_signal",
        "print_status",
        "print_progress",
        "remaining_time",
        "end_time",
        "subtask_name",
        "print_type",
        "processing_material",
        "check_in_remaining",
        "ip_address",
        "serial",
    }
    assert _existing(PRINTER_BINARY_SENSORS, coordinator) == (
        LASER_BINARY_SENSOR_KEYS | {"hms", "print_error", "online", "firmware_update"}
    )


def test_fdm_entities_are_gated_off_on_the_r1():
    coordinator = _r1()
    sensors = _existing(PRINTER_SENSORS, coordinator)
    for key in (
        "bed_temp",
        "target_bed_temp",
        "nozzle_temp",
        "target_nozzle_temp",
        "chamber_temp",
        "aux_fan_speed",
        "chamber_fan_speed",
        "cooling_fan_speed",
        "heatbreak_fan_speed",
        "speed_profile",
        "airduct_mode",
        "stage",
        "current_layer",
        "total_layers",
        "active_tray",
        "filament_change_status",
        "nozzle_diameter",
        "nozzle_type",
        "print_weight",
        "print_length",
        "sdcard_status",
        "external_storage_total",
    ):
        assert key not in sensors, key
    binary_sensors = _existing(PRINTER_BINARY_SENSORS, coordinator)
    for key in ("extruder_filament_state", "door_open", "timelapse"):
        assert key not in binary_sensors, key
    assert _existing(VIRTUAL_TRAY_SENSORS, coordinator) == set()
    assert _existing(VIRTUAL_TRAY_BINARY_SENSORS, coordinator) == set()


def test_printers_are_unaffected():
    coordinator = _coordinator(Printers.P1P, P1P["get_version"])
    sensors = _existing(PRINTER_SENSORS, coordinator)
    assert {"bed_temp", "nozzle_temp", "stage", "current_layer"} <= sensors
    assert not LASER_SENSOR_KEYS & sensors
    assert not LASER_BINARY_SENSOR_KEYS & _existing(PRINTER_BINARY_SENSORS, coordinator)
    assert _existing(VIRTUAL_TRAY_SENSORS, coordinator) == {"external_spool"}


def test_idle_values():
    coordinator = _r1("push_idle")
    assert _value("print_status", coordinator) == "idle"
    assert _value("laser_task_type", coordinator) == "idle"
    assert _value("laser_exhaust_fan", coordinator) == 0
    assert _value("water_cooling_state", coordinator) == 1
    assert _value("water_temperature", coordinator) == pytest.approx(9.63, abs=0.01)
    assert _value("water_flow_rate", coordinator) == 0
    assert _value("water_level", coordinator) == 0
    assert _value("laser_power_rating", coordinator) == 55
    assert _value("laser_stage_progress", coordinator) is None
    assert _value("processing_material", coordinator) is None
    assert _is_on("fire_extinguisher_connected", coordinator) is True
    assert _is_on("fire_extinguisher_problem", coordinator) is False


def test_mid_job_values():
    coordinator = _r1("push_laser_job_running")
    assert _value("print_status", coordinator) == "running"
    assert _value("print_progress", coordinator) == 56
    assert _value("remaining_time", coordinator) == 11
    assert _value("subtask_name", coordinator) == "sample_job"
    assert _value("print_type", coordinator) == "cloud"
    assert _value("laser_task_type", coordinator) == "laser_job"
    assert _value("laser_stage_progress", coordinator) == 55
    assert _value("laser_stage_remaining_time", coordinator) == 682
    assert _value("processing_material", coordinator) == "3mm Basswood Plywood"
    assert _value("laser_exhaust_fan", coordinator) == 1600
    assert _value("water_cooling_state", coordinator) == 2
    assert _value("water_flow_rate", coordinator) == 1997
    assert _is_on("fire_extinguisher_connected", coordinator) is True
    assert _is_on("fire_extinguisher_problem", coordinator) is False


@pytest.mark.parametrize(
    "platform", [button, fan, image, light, number, select, switch, update]
)
def test_no_control_entities_on_the_r1(platform, monkeypatch):
    coordinator = _r1()
    coordinator.get_option_enabled.return_value = True
    monkeypatch.setattr(
        "custom_components.bambu_lab.panda_entities.platform_entities",
        lambda *_: [],
    )
    hass = SimpleNamespace(data={DOMAIN: {"entry": coordinator}})
    entry = SimpleNamespace(entry_id="entry", data={"serial": "TESTSERIAL"})
    entities = []
    asyncio.run(platform.async_setup_entry(hass, entry, entities.extend))
    assert entities == []


@pytest.mark.parametrize(
    "service", ["send_command", "send_json", "print_project_file", "move_axis"]
)
def test_write_services_are_refused_on_the_r1(service):
    coordinator = SimpleNamespace(get_model=_r1().get_model)
    coordinator._service_call_send_gcode = MagicMock()
    coordinator._service_call_send_json = MagicMock()
    coordinator._service_call_print_project_file = MagicMock()
    coordinator._service_call_move_axis = MagicMock()

    assert (
        BambuDataUpdateCoordinator._run_service_call(coordinator, {"service": service})
        is False
    )
    coordinator._service_call_send_gcode.assert_not_called()
    coordinator._service_call_send_json.assert_not_called()
    coordinator._service_call_print_project_file.assert_not_called()
    coordinator._service_call_move_axis.assert_not_called()
