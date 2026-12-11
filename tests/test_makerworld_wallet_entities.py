"""The eight MakerWorld wallet sensors, built as real entities."""

from unittest.mock import MagicMock

import pytest

pytest.importorskip("homeassistant")

from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass

from custom_components.bambu_lab.definitions import MAKERWORLD_SENSORS
from custom_components.bambu_lab.pybambu.makerworld import MakerWorldProfile
from custom_components.bambu_lab.sensor import BambuLabMakerWorldSensor

# Same shape as the real wallet-service/summary and income/details responses
# (see tests/pybambu/test_makerworld.py), with example amounts.
PROFILE = {"uid": 1234567890, "name": "Some Creator", "handle": "somecreator"}
WALLET = {
    "currency": "USD",
    "totalIncome": 250.5,
    "pendingIncome": 40,
    "remainingToTransfer": 110.25,
    "transferred": 100,
    "withdrawing": 5,
    "withdrawalThreshold": 10,
    "withdrawalLimitMonthly": 5000,
    "withdrawalLimitMonthlyRest": 4000,
}
INCOME = {
    "total": 250.5,
    "exclusivePointsRedemption": 66,
    "makersSupplyIncentive": 150.5,
    "modelSale": 34,
}

# key -> (expected state, state class)
WALLET_SENSORS = {
    "makerworld_wallet_balance": (110.25, SensorStateClass.TOTAL),
    "makerworld_wallet_income": (250.5, SensorStateClass.TOTAL),
    "makerworld_wallet_pending": (40, SensorStateClass.TOTAL),
    "makerworld_wallet_transferred": (100, SensorStateClass.TOTAL),
    "makerworld_wallet_withdrawing": (5, SensorStateClass.TOTAL),
    "makerworld_commission_income": (150.5, SensorStateClass.TOTAL),
    "makerworld_exclusive_point_income": (66, SensorStateClass.TOTAL),
    "makerworld_model_sales_income": (34, SensorStateClass.TOTAL),
}


def _coordinator(profile):
    coordinator = MagicMock()
    coordinator.data = profile
    coordinator.last_update_success = True
    coordinator.unique_id_prefix = "makerworld_example"
    return coordinator


def _sensor(coordinator, key):
    description = next(d for d in MAKERWORLD_SENSORS if d.key == key)
    return BambuLabMakerWorldSensor(coordinator, description)


@pytest.fixture
def coordinator():
    return _coordinator(
        MakerWorldProfile.from_json(PROFILE, None, None, WALLET, INCOME)
    )


def test_all_eight_wallet_sensors_exist():
    keys = {d.key for d in MAKERWORLD_SENSORS}
    assert set(WALLET_SENSORS) <= keys


@pytest.mark.parametrize("key", WALLET_SENSORS)
def test_wallet_sensor_reports_money_in_the_account_currency(coordinator, key):
    value, state_class = WALLET_SENSORS[key]
    sensor = _sensor(coordinator, key)
    assert sensor.unique_id == f"makerworld_example_{key}"
    assert sensor.native_value == value
    assert sensor.device_class == SensorDeviceClass.MONETARY
    assert sensor.state_class == state_class
    assert sensor.native_unit_of_measurement == "USD"
    assert sensor.available
    # Read-only and opt-in: an account outside the creator programmes reads 0.
    assert sensor.entity_description.entity_registry_enabled_default is False


@pytest.mark.parametrize("key", WALLET_SENSORS)
def test_currency_follows_the_account(coordinator, key):
    coordinator.data.wallet_currency = "EUR"
    assert _sensor(coordinator, key).native_unit_of_measurement == "EUR"


def test_balance_carries_the_payout_rules_as_attributes(coordinator):
    sensor = _sensor(coordinator, "makerworld_wallet_balance")
    assert sensor.extra_state_attributes == {
        "payout_threshold": 10,
        "monthly_payout_limit": 5000,
        "monthly_payout_limit_remaining": 4000,
    }


def test_model_sales_carries_the_endpoint_total(coordinator):
    sensor = _sensor(coordinator, "makerworld_model_sales_income")
    assert sensor.extra_state_attributes == {"all_sources_total": 250.5}


def test_account_without_a_wallet_reads_unknown_not_broken():
    sensor = _sensor(
        _coordinator(MakerWorldProfile.from_json(PROFILE, None, None, None, None)),
        "makerworld_wallet_balance",
    )
    assert sensor.native_value is None
    assert sensor.native_unit_of_measurement is None
    assert sensor.extra_state_attributes["payout_threshold"] is None


def test_sensors_are_unavailable_without_a_profile():
    sensor = _sensor(_coordinator(None), "makerworld_wallet_balance")
    assert not sensor.available
    assert sensor.native_value is None
    assert sensor.native_unit_of_measurement is None
    assert sensor.extra_state_attributes == {}


def test_no_monetary_sensor_uses_total_increasing():
    # Home Assistant rejects the pair at runtime with a warning, but only once
    # the entity is added, so constructing the entity never shows it.
    for description in MAKERWORLD_SENSORS:
        if description.device_class == SensorDeviceClass.MONETARY:
            assert description.state_class in (None, SensorStateClass.TOTAL)
