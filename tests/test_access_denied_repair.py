"""Which repair an MQTT access denied raises (issue #2469).

A printer connected through Bambu's cloud broker logs in with the account's auth token,
not the LAN access code. When Bambu Cloud stops accepting the token, the broker refuses
the connection with access denied, and the fix is to sign in again, not to read a new
access code off the printer.

Run in a Home Assistant Python environment; skips when Home Assistant is absent.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

pytest.importorskip("homeassistant")

from custom_components.bambu_lab import coordinator as coordinator_module
from custom_components.bambu_lab.coordinator import BambuDataUpdateCoordinator
from custom_components.bambu_lab.pybambu import bambu_cloud as bambu_cloud_module

SERIAL = "TESTSERIAL"
CLOUD_OPTIONS = {
    "name": "Printer",
    "region": "Europe",
    "email": "user@example.com",
    "username": "u_1",
    "auth_token": "expired-token",
    "access_code": "12345678",
}


class FakeResponse:
    def __init__(self, status_code, payload=None):
        self.status_code = status_code
        self.text = "" if payload is None else str(payload)
        self._payload = payload

    def json(self):
        return self._payload


@pytest.fixture
def created_issues(monkeypatch):
    registry = MagicMock()
    registry.async_get_issue.return_value = None
    monkeypatch.setattr(
        coordinator_module.issue_registry, "async_get", lambda _hass: registry
    )
    create = MagicMock()
    monkeypatch.setattr(coordinator_module.issue_registry, "async_create_issue", create)
    monkeypatch.setattr(
        coordinator_module.issue_registry, "async_delete_issue", MagicMock()
    )
    monkeypatch.setattr(coordinator_module.device_registry, "async_get", MagicMock())
    monkeypatch.setattr(
        coordinator_module.device_registry,
        "async_entries_for_config_entry",
        lambda *_: [],
    )
    return lambda: [call.kwargs["issue_id"] for call in create.call_args_list]


def _bind_response(monkeypatch, response):
    def fake_get(_url, **_kwargs):
        return response

    monkeypatch.setattr(
        bambu_cloud_module,
        "CONNECTION_MECHANISM",
        bambu_cloud_module.ConnectionMechanismEnum.REQUESTS,
    )
    monkeypatch.setattr(bambu_cloud_module.requests, "get", fake_get)


def _coordinator(options):
    coordinator = object.__new__(BambuDataUpdateCoordinator)
    coordinator._shutdown = False
    coordinator._access_denied_handled = False
    coordinator._listening_for_printer = False
    coordinator._announcement_listener = None
    coordinator._hass = coordinator.hass = MagicMock()
    coordinator._hass.async_add_executor_job = AsyncMock(
        side_effect=lambda func, *args: func(*args)
    )
    coordinator._hass.config_entries.async_reload = AsyncMock()
    coordinator.config_entry = SimpleNamespace(
        entry_id="entry",
        data={"serial": SERIAL, "device_type": "H2D"},
        options=options,
    )
    coordinator.client = MagicMock()
    coordinator.client.get_device().info.serial = SERIAL
    return coordinator


def test_cloud_printer_with_rejected_token_asks_to_sign_in_again(
    created_issues, monkeypatch
):
    _bind_response(monkeypatch, FakeResponse(401, {"message": "Unauthorized"}))
    coordinator = _coordinator({**CLOUD_OPTIONS, "local_mqtt": False})

    asyncio.run(coordinator._async_handle_access_denied())

    assert created_issues() == [f"authentication_failed_{SERIAL}"]


def test_lan_printer_with_rejected_token_still_reports_the_access_code(
    created_issues, monkeypatch
):
    # A LAN connection logs in with the access code, so a rejected cloud token
    # doesn't explain the refusal: keep pointing at the access code.
    _bind_response(monkeypatch, FakeResponse(401, {"message": "Unauthorized"}))
    coordinator = _coordinator({**CLOUD_OPTIONS, "local_mqtt": True})

    asyncio.run(coordinator._async_handle_access_denied())

    assert created_issues() == [f"access_code_rejected_{SERIAL}"]


def test_cloud_printer_unreachable_cloud_reports_the_access_code_as_before(
    created_issues, monkeypatch
):
    # A server error says nothing about the token, so behaviour is unchanged.
    _bind_response(monkeypatch, FakeResponse(503, {"message": "Unavailable"}))
    coordinator = _coordinator({**CLOUD_OPTIONS, "local_mqtt": False})

    asyncio.run(coordinator._async_handle_access_denied())

    assert created_issues() == [f"access_code_rejected_{SERIAL}"]


def test_cloud_printer_with_valid_token_and_same_code_raises_nothing(
    created_issues, monkeypatch
):
    devices = {"devices": [{"dev_id": SERIAL, "dev_access_code": "12345678"}]}
    _bind_response(monkeypatch, FakeResponse(200, devices))
    coordinator = _coordinator({**CLOUD_OPTIONS, "local_mqtt": False})

    asyncio.run(coordinator._async_handle_access_denied())

    assert created_issues() == []


def test_device_list_still_returns_none_when_token_rejected(monkeypatch):
    # Callers that don't ask for the auth error keep the old None result.
    _bind_response(monkeypatch, FakeResponse(401, {"message": "Unauthorized"}))
    cloud = bambu_cloud_module.BambuCloud("Europe", "e", "u_1", "expired-token")

    assert cloud.get_device_list() is None
