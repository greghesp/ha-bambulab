"""The send_json service sends a raw JSON payload to the printer, answering success or failure."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

pytest.importorskip("homeassistant")

from custom_components.bambu_lab.coordinator import BambuDataUpdateCoordinator


def _coordinator(publish_result):
    """A coordinator whose client publishes with the given result."""
    coordinator = object.__new__(BambuDataUpdateCoordinator)
    coordinator.client = SimpleNamespace(
        publish_to_printer=MagicMock(return_value=publish_result)
    )
    return coordinator


def test_a_valid_json_payload_is_sent_and_reports_success():
    coordinator = _coordinator(True)

    result = BambuDataUpdateCoordinator._service_call_send_json(
        coordinator, {"payload": '{"pushing": {"command": "get_version"}}'}
    )

    # The response is a dict: Home Assistant requires one from a service that
    # only answers with a response.
    assert result == {"result": True}
    coordinator.client.publish_to_printer.assert_called_once_with(
        '{"pushing": {"command": "get_version"}}'
    )


def test_a_publish_failure_is_reported():
    coordinator = _coordinator(False)

    result = BambuDataUpdateCoordinator._service_call_send_json(
        coordinator, {"payload": '{"pushing": {"command": "get_version"}}'}
    )

    assert result == {"result": False}


@pytest.mark.parametrize(
    "data",
    [
        {},
        {"payload": ""},
        {"payload": 42},
        {"payload": "not json"},
        {"payload": '{"pushing": '},
    ],
)
def test_an_invalid_payload_is_refused_without_sending(data):
    coordinator = _coordinator(True)

    result = BambuDataUpdateCoordinator._service_call_send_json(coordinator, data)

    assert result == {"result": False}
    coordinator.client.publish_to_printer.assert_not_called()


def test_send_json_is_refused_on_the_r1():
    coordinator = SimpleNamespace(
        get_model=MagicMock(
            return_value=SimpleNamespace(
                info=SimpleNamespace(device_type="R1"),
                print_fun=SimpleNamespace(mqtt_signature_required=False),
            )
        )
    )
    coordinator._service_call_send_json = MagicMock()

    assert (
        BambuDataUpdateCoordinator._run_service_call(
            coordinator, {"service": "send_json"}
        )
        is False
    )
    coordinator._service_call_send_json.assert_not_called()


class _SerialTarget:
    """A coordinator with a serial and a device id, for _is_service_call_for_me."""

    def __init__(self, serial="01P00C000000001"):
        self.client = SimpleNamespace(_serial=serial)
        self._hass = SimpleNamespace(data={})
        self.get_ha_printer_device = lambda: SimpleNamespace(id="ha-device-1")


def test_the_printers_own_serial_selects_it():
    coordinator = _SerialTarget()

    assert (
        BambuDataUpdateCoordinator._is_service_call_for_me(
            coordinator, {"serial": "01P00C000000001"}
        )
        is True
    )


def test_another_printers_serial_selects_nothing():
    coordinator = _SerialTarget()

    assert (
        BambuDataUpdateCoordinator._is_service_call_for_me(
            coordinator, {"serial": "01P00C999999999"}
        )
        is False
    )


def test_a_device_id_wins_over_a_serial(monkeypatch):
    from custom_components.bambu_lab import coordinator as coordinator_module

    dev_reg = SimpleNamespace(async_get=lambda device_id: None)
    monkeypatch.setattr(
        coordinator_module.device_registry, "async_get", lambda hass: dev_reg
    )
    coordinator = _SerialTarget()

    assert (
        BambuDataUpdateCoordinator._is_service_call_for_me(
            coordinator,
            {"device_id": "ha-device-1", "serial": "01P00C999999999"},
        )
        is True
    )
    assert (
        BambuDataUpdateCoordinator._is_service_call_for_me(
            coordinator,
            {"device_id": "another-device", "serial": "01P00C000000001"},
        )
        is False
    )
