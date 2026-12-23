"""Optional entity checks: run in a Home Assistant Python environment.

The lightweight pybambu CI suite does not install Home Assistant. These tests
skip when it is absent and make no service call or MQTT connection.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

pytest.importorskip("homeassistant")

from homeassistant.exceptions import HomeAssistantError

from custom_components.bambu_lab.definitions import PRINTER_SENSORS
from custom_components.bambu_lab.fan import FANS, BambuLabFan
from custom_components.bambu_lab.pybambu.const import FansEnum, Features, Printers
from custom_components.bambu_lab.pybambu.models import Device
from custom_components.bambu_lab.sensor import BambuLabSensor


@pytest.fixture
def fan():
    coordinator = MagicMock()
    coordinator.last_update_success = True
    coordinator.get_model().fans.set_fan_speed.return_value = True
    chamber_fan = next(d for d in FANS if d.key == "chamber_fan")
    return BambuLabFan(
        coordinator,
        chamber_fan,
        SimpleNamespace(data={"serial": "TESTSERIAL"}),
    )


def make_coordinator(model):
    """A coordinator over a real Device, so supports_feature runs the real table."""
    client = MagicMock()
    client._device_type = model
    client.slicer_settings.custom_filaments = {}
    device = Device(client)
    client._device = device
    device.info.device_type = model
    device.info.sw_ver = "01.02.00.00"
    coordinator = MagicMock()
    coordinator.get_model.return_value = device
    return coordinator


@pytest.mark.parametrize("model", list(Printers))
def test_each_fan_and_sensor_key_exists_once_per_model(model):
    coordinator = make_coordinator(model)
    for descriptions in (FANS, PRINTER_SENSORS):
        keys = [d.key for d in descriptions if d.exists_fn(coordinator)]
        assert len(keys) == len(set(keys)), f"duplicate keys on {model}"

    # A1-series printers have no fans and the R1 laser has no controls; the rest
    # have the chamber fan. This also proves the feature table really ran rather
    # than a permissive mock.
    has_fans = model not in (Printers.A1, Printers.A1MINI, Printers.A2L, Printers.R1)
    chamber_fan = next(d for d in FANS if d.key == "chamber_fan")
    assert chamber_fan.exists_fn(coordinator) is has_fans, f"chamber fan on {model}"


@pytest.mark.parametrize(
    "model,expected",
    [
        (Printers.H3C, True),
        (Printers.P3C, True),
        (Printers.P2S, True),
        (Printers.X1C, False),
        (Printers.P1S, False),
        (Printers.X2D, False),
        (Printers.H2C, False),
        (Printers.H2D, False),
        (Printers.H2DPRO, False),
        (Printers.H2S, False),
    ],
)
def test_swapped_aux_fan_feature_table(model, expected):
    assert (
        make_coordinator(model).get_model().supports_feature(Features.SWAPPED_AUX_FAN)
        is expected
    )


@pytest.mark.parametrize("percentage", [0, 20, 100])
def test_turn_on_preserves_percentage(fan, percentage):
    fan.turn_on(percentage=percentage)
    fan.coordinator.get_model().fans.set_fan_speed.assert_called_once_with(
        FansEnum.CHAMBER, percentage
    )


def test_turn_on_without_percentage_defaults_to_full_speed(fan):
    fan.turn_on()
    fan.coordinator.get_model().fans.set_fan_speed.assert_called_once_with(
        FansEnum.CHAMBER, 100
    )


def test_failed_publish_raises_service_error(fan):
    fan.coordinator.get_model().fans.set_fan_speed.return_value = False
    with pytest.raises(HomeAssistantError, match="could not be published"):
        fan.set_percentage(20)


def test_turn_off_requests_zero(fan):
    fan.turn_off()
    fan.coordinator.get_model().fans.set_fan_speed.assert_called_once_with(
        FansEnum.CHAMBER, 0
    )


def test_h3c_has_separate_exhaust_and_chamber_entities():
    coordinator = MagicMock()
    coordinator.get_model().info.device_type = Printers.H3C
    entry = SimpleNamespace(data={"serial": "TESTSERIAL"})
    descriptions = {description.key: description for description in FANS}
    assert descriptions["chamber_fan"].exists_fn(coordinator)
    assert descriptions["ams3h_chamber_fan"].exists_fn(coordinator)
    exhaust = BambuLabFan(coordinator, descriptions["chamber_fan"], entry)
    chamber = BambuLabFan(coordinator, descriptions["ams3h_chamber_fan"], entry)
    assert exhaust.unique_id == "TESTSERIAL_chamber_fan"
    assert chamber.unique_id == "TESTSERIAL_ams3h_chamber_fan"
    assert exhaust.entity_description.translation_key == "exhaust_fan"
    assert chamber.entity_description.translation_key == "chamber_fan"

    sensors = {description.key: description for description in PRINTER_SENSORS}
    assert sensors["chamber_fan_speed"].exists_fn(coordinator)
    assert sensors["ams3h_chamber_fan_speed"].exists_fn(coordinator)


@pytest.mark.parametrize(
    "key,expected_translation,fan_type",
    [
        ("cooling_fan", "part_fan", FansEnum.PART_COOLING),
        ("aux_fan", "right_aux_fan", FansEnum.AUXILIARY),
        ("secondary_aux_fan", "left_aux_fan", FansEnum.SECONDARY_AUXILIARY),
        ("chamber_fan", "exhaust_fan", FansEnum.CHAMBER),
        ("ams3h_chamber_fan", "chamber_fan", FansEnum.AMS3H_CHAMBER),
    ],
)
def test_h3c_fan_names_and_commands_match_printer(key, expected_translation, fan_type):
    coordinator = MagicMock()
    coordinator.get_model().info.device_type = Printers.H3C
    coordinator.get_model().fans.ams3h_chamber_fan_controllable = True
    coordinator.get_model().fans.secondary_aux_fan_locked_off = False
    coordinator.get_model().fans.set_fan_speed.return_value = True
    description = next(d for d in FANS if d.key == key and d.exists_fn(coordinator))
    fan = BambuLabFan(
        coordinator, description, SimpleNamespace(data={"serial": "TESTSERIAL"})
    )
    assert fan.unique_id == f"TESTSERIAL_{key}"
    assert fan.translation_key == expected_translation
    description.value_fn(coordinator.get_model())
    coordinator.get_model().fans.get_fan_speed.assert_called_once_with(fan_type)
    fan.set_percentage(60)
    coordinator.get_model().fans.set_fan_speed.assert_called_once_with(fan_type, 60)


@pytest.mark.parametrize(
    "key,expected_translation,fan_type",
    [
        ("cooling_fan_speed", "part_fan_speed", FansEnum.PART_COOLING),
        ("aux_fan_speed", "right_aux_fan_speed", FansEnum.AUXILIARY),
        ("secondary_aux_fan_speed", "left_aux_fan_speed", FansEnum.SECONDARY_AUXILIARY),
        ("chamber_fan_speed", "exhaust_fan_speed", FansEnum.CHAMBER),
        ("ams3h_chamber_fan_speed", "chamber_fan_speed", FansEnum.AMS3H_CHAMBER),
    ],
)
def test_h3c_fan_speed_sensor_names_match_printer(key, expected_translation, fan_type):
    coordinator = MagicMock()
    coordinator.get_model().info.device_type = Printers.H3C
    coordinator.get_model().info.serial = "TESTSERIAL"
    description = next(
        d for d in PRINTER_SENSORS if d.key == key and d.exists_fn(coordinator)
    )
    sensor = BambuLabSensor(coordinator, description)
    assert sensor.unique_id == f"TESTSERIAL_{key}"
    assert sensor.translation_key == expected_translation
    description.value_fn(sensor)
    coordinator.get_model().fans.get_fan_speed.assert_called_once_with(fan_type)


def test_ams3h_chamber_fan_unknown_and_mode_restriction():
    coordinator = MagicMock()
    coordinator.get_model().info.device_type = Printers.H3C
    coordinator.get_model().fans.get_fan_speed.return_value = None
    coordinator.get_model().fans.ams3h_chamber_fan_controllable = False
    description = next(
        description for description in FANS if description.key == "ams3h_chamber_fan"
    )
    fan = BambuLabFan(
        coordinator, description, SimpleNamespace(data={"serial": "TESTSERIAL"})
    )
    assert fan.is_on is None
    assert fan.percentage is None
    with pytest.raises(HomeAssistantError, match="not controllable"):
        fan.set_percentage(60)
    coordinator.get_model().fans.set_fan_speed.assert_not_called()


@pytest.mark.parametrize("model", [Printers.X1C, Printers.X2D, Printers.H2D])
def test_h3c_fan_entities_are_not_exposed_on_other_models(model):
    coordinator = MagicMock()
    coordinator.get_model().info.device_type = model
    descriptions = {description.key: description for description in FANS}
    assert not descriptions["ams3h_chamber_fan"].exists_fn(coordinator)


def secondary_aux_fan(locked_off):
    coordinator = MagicMock()
    coordinator.get_model().info.device_type = Printers.P2S
    coordinator.get_model().fans.secondary_aux_fan_locked_off = locked_off
    coordinator.get_model().fans.set_fan_speed.return_value = True
    description = next(
        description for description in FANS if description.key == "secondary_aux_fan"
    )
    return BambuLabFan(
        coordinator, description, SimpleNamespace(data={"serial": "TESTSERIAL"})
    )


def test_secondary_aux_fan_locked_off_by_airduct_mode_raises():
    fan = secondary_aux_fan(locked_off=True)
    with pytest.raises(HomeAssistantError, match="airduct mode"):
        fan.turn_on()
    fan.coordinator.get_model().fans.set_fan_speed.assert_not_called()


def test_secondary_aux_fan_locked_off_can_still_be_turned_off():
    fan = secondary_aux_fan(locked_off=True)
    fan.turn_off()
    fan.coordinator.get_model().fans.set_fan_speed.assert_called_once_with(
        FansEnum.SECONDARY_AUXILIARY, 0
    )


def test_secondary_aux_fan_can_be_turned_on_when_not_locked():
    fan = secondary_aux_fan(locked_off=False)
    fan.turn_on(percentage=50)
    fan.coordinator.get_model().fans.set_fan_speed.assert_called_once_with(
        FansEnum.SECONDARY_AUXILIARY, 50
    )


@pytest.mark.parametrize("model", [Printers.X2D, Printers.X1C])
def test_default_aux_names_on_unswapped_printers(model):
    """Without the swaptek feature the aux fans keep their default left/right names."""
    coordinator = make_coordinator(model)
    description = next(
        d for d in FANS if d.key == "aux_fan" and d.exists_fn(coordinator)
    )
    fan = BambuLabFan(
        coordinator, description, SimpleNamespace(data={"serial": "TESTSERIAL"})
    )
    assert fan.unique_id == "TESTSERIAL_aux_fan"
    assert fan.entity_description.translation_key == "left_aux_fan"

    sensor = next(
        d
        for d in PRINTER_SENSORS
        if d.key == "aux_fan_speed" and d.exists_fn(coordinator)
    )
    assert sensor.translation_key == "left_aux_fan_speed"


@pytest.mark.parametrize("model", [Printers.H3C, Printers.P2S])
@pytest.mark.parametrize(
    "key,expected_translation",
    [
        ("aux_fan", "right_aux_fan"),
        ("secondary_aux_fan", "left_aux_fan"),
    ],
)
def test_swaptek_printers_use_the_swapped_names(model, key, expected_translation):
    """The swaptek feature flips the aux fan names to match the printer screen."""
    coordinator = make_coordinator(model)
    description = next(d for d in FANS if d.key == key and d.exists_fn(coordinator))
    assert description.translation_key == expected_translation

    sensor = next(
        d
        for d in PRINTER_SENSORS
        if d.key == key + "_speed" and d.exists_fn(coordinator)
    )
    assert sensor.translation_key == expected_translation + "_speed"
