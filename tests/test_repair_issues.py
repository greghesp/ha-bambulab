"""Repairs are raised again after a Home Assistant restart (issue #1996).

Home Assistant saves non-persistent repairs and loads them back inactive (hidden) on the
next start. They only show again once the integration creates them again.

Run in a Home Assistant Python environment; skips when Home Assistant is absent.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

pytest.importorskip("homeassistant")

from custom_components.bambu_lab import coordinator as coordinator_module
from custom_components.bambu_lab.coordinator import BambuDataUpdateCoordinator
from custom_components.bambu_lab.pybambu.models import PrintFun

DEVELOPER_MODE_OFF = {"flag3": 0x229F}  # A1 mini on 01.07.02.00, from issue #1851
ISSUE_ID = "mqtt_encryption_enabled_TESTSERIAL"


@pytest.fixture
def registry(monkeypatch):
    registry = MagicMock()
    registry.async_get_issue.return_value = None
    monkeypatch.setattr(
        coordinator_module.issue_registry, "async_get", lambda _hass: registry
    )
    monkeypatch.setattr(
        coordinator_module.issue_registry, "async_create_issue", MagicMock()
    )
    monkeypatch.setattr(
        coordinator_module.issue_registry, "async_delete_issue", MagicMock()
    )
    return registry


@pytest.fixture
def coordinator(registry, monkeypatch):
    monkeypatch.setattr(coordinator_module.device_registry, "async_get", MagicMock())
    monkeypatch.setattr(
        coordinator_module.device_registry,
        "async_entries_for_config_entry",
        lambda *_: [],
    )

    coordinator = object.__new__(BambuDataUpdateCoordinator)
    coordinator._shutdown = False
    coordinator._controls_set_up = False
    coordinator._hass = coordinator.hass = MagicMock()
    coordinator.config_entry = SimpleNamespace(
        entry_id="entry",
        data={"serial": "TESTSERIAL", "device_type": "A1MINI"},
        options={"name": "Printer"},
    )
    coordinator.client = MagicMock()
    coordinator.client.get_device().info.serial = "TESTSERIAL"
    coordinator._reinitialize_sensors = MagicMock()
    return coordinator


def _created_issue_ids():
    return [
        call.kwargs["issue_id"]
        for call in coordinator_module.issue_registry.async_create_issue.call_args_list
    ]


def test_repair_restored_inactive_after_restart_is_raised_again(coordinator, registry):
    registry.async_get_issue.return_value = SimpleNamespace(active=False)
    print_fun = PrintFun(
        client=SimpleNamespace(callback=coordinator.event_handler_internal)
    )

    print_fun.print_update(DEVELOPER_MODE_OFF)

    assert _created_issue_ids() == [ISSUE_ID]


def test_repair_already_shown_is_not_created_again(coordinator, registry):
    registry.async_get_issue.return_value = SimpleNamespace(active=True)

    coordinator._report_encryption_enabled_issue()

    coordinator_module.issue_registry.async_create_issue.assert_not_called()


def test_new_repair_is_created(coordinator, registry):
    coordinator._report_no_external_storage_issue()

    assert _created_issue_ids() == ["no_external_storage_TESTSERIAL"]


def _created_device_placeholder():
    call = coordinator_module.issue_registry.async_create_issue.call_args
    return call.kwargs["translation_placeholders"]["device"]


def test_repair_names_the_configured_printer(coordinator):
    coordinator._report_encryption_enabled_issue()

    assert _created_device_placeholder() == "'Printer'"


def test_repair_for_an_entry_saved_without_a_name_uses_the_device_name(
    coordinator, monkeypatch
):
    # LAN setups made before v2.2.17 saved an empty name (issue #2429).
    coordinator.config_entry.options = {"name": ""}
    printer = SimpleNamespace(
        identifiers={("bambu_lab", "TESTSERIAL")},
        name="A1MINI_TESTSERIAL",
        name_by_user="Garage A1",
    )
    monkeypatch.setattr(
        coordinator_module.device_registry,
        "async_entries_for_config_entry",
        lambda *_: [printer],
    )

    coordinator._report_encryption_enabled_issue()

    assert _created_device_placeholder() == "'Garage A1'"


def test_repair_for_an_entry_saved_without_a_name_before_the_device_exists(
    coordinator,
):
    coordinator.config_entry.options = {"name": ""}

    coordinator._report_encryption_enabled_issue()

    assert _created_device_placeholder() == "'A1MINI-TESTSERIAL'"
