"""Optional cloud printer lookup checks: run in a Home Assistant Python environment.

The lightweight pybambu CI suite does not install Home Assistant, so these
tests skip when it is absent.

The account in use may not own the printer being set up, for example when
another printer's account is the saved one. Its other printers must not be used.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

pytest.importorskip("homeassistant")

from custom_components.bambu_lab import config_flow
from custom_components.bambu_lab.config_flow import (
    BambuLabFlowHandler,
    BambuOptionsFlowHandler,
)


def _printer(serial, name):
    return {
        "dev_id": serial,
        "name": name,
        "dev_product_name": "X1 Carbon",
        "dev_access_code": "12345678",
    }


WANTED = _printer("WANTED", "Wanted printer")
OTHER = _printer("OTHER", "Other printer")
USER_INPUT = {
    "host": "",
    "skip_local_mqtt": True,
    "access_code": "12345678",
    "enable_model_cache": True,
    "enable_timelapse_cache": True,
    "usage_hours": "0",
    "advanced": {"disable_ssl_verify": False, "enable_firmware_update": False},
}


def _add_flow():
    flow = BambuLabFlowHandler()
    flow.serial = "WANTED"
    return flow


def _options_flow():
    entry = SimpleNamespace(
        entry_id="printer",
        data={"serial": "WANTED", "device_type": "X1C"},
        options={
            "region": "Europe",
            "email": "user@example.com",
            "auth_token": "token",
        },
    )
    return BambuOptionsFlowHandler(entry)


FLOWS = pytest.mark.parametrize("build", [_add_flow, _options_flow])


@pytest.fixture
def submit(monkeypatch):
    def _submit(build, device_list, cloud_mqtt_result=0):
        monkeypatch.setattr(config_flow, "BambuCloud", MagicMock())
        client = MagicMock(try_connection=AsyncMock(return_value=cloud_mqtt_result))
        client.get_device.return_value.info.ip_address = "192.0.2.1"
        monkeypatch.setattr(config_flow, "BambuClient", lambda config: client)

        async def run_in_executor(func, *args):
            return func(*args)

        flow = build()
        flow.hass = MagicMock()
        flow.hass.async_add_executor_job = run_in_executor
        flow.hass.config_entries.async_reload = AsyncMock()
        flow._bambu_cloud = MagicMock(username="u_1", auth_token="token")
        flow._bambu_cloud.get_device_list.return_value = device_list
        flow.async_create_entry = MagicMock(return_value={"type": "create_entry"})
        result = asyncio.run(flow.async_step_Bambu_Lan(dict(USER_INPUT)))
        return flow, result

    return _submit


MISSING = pytest.mark.parametrize(
    "device_list", [[OTHER], []], ids=["other_printer", "empty"]
)


@MISSING
def test_adding_a_printer_missing_from_the_account_aborts(submit, device_list):
    flow, result = submit(_add_flow, device_list)

    assert result.get("reason") == "device_not_found"
    flow.async_create_entry.assert_not_called()


@MISSING
@pytest.mark.parametrize("cloud_mqtt_result", [-1, 5], ids=["timeout", "denied"])
def test_reconfiguring_a_printer_the_account_cannot_reach_aborts(
    submit, device_list, cloud_mqtt_result
):
    flow, result = submit(_options_flow, device_list, cloud_mqtt_result)

    assert result.get("reason") == "device_not_found"
    flow.hass.config_entries.async_update_entry.assert_not_called()


@MISSING
def test_reconfiguring_a_printer_missing_from_the_list_uses_cloud_mqtt(
    submit, device_list
):
    # Bambu Cloud can return an empty device list for an account that still
    # reaches the printer over cloud MQTT (issue 2096).
    def build():
        flow = _options_flow()
        flow._config_entry.options["name"] = "Saved name"
        return flow

    flow, result = submit(build, device_list)

    assert result == {"type": "create_entry"}
    update = flow.hass.config_entries.async_update_entry.call_args.kwargs
    assert update["title"] == "WANTED"
    assert update["options"]["name"] == "Saved name"
    assert update["options"]["auth_token"] == "token"


@MISSING
def test_reconfiguring_a_printer_missing_from_the_list_shows_the_form(
    monkeypatch, device_list
):
    client = MagicMock(try_connection=AsyncMock(return_value=0))
    client.get_device.return_value.info.ip_address = "192.0.2.1"
    monkeypatch.setattr(config_flow, "BambuClient", lambda config: client)

    async def run_in_executor(func, *args):
        return func(*args)

    flow = _options_flow()
    flow._config_entry.options["access_code"] = "87654321"
    flow.hass = MagicMock()
    flow.hass.async_add_executor_job = run_in_executor
    flow._bambu_cloud = MagicMock(username="u_1", auth_token="token")
    flow._bambu_cloud.get_device_list.return_value = device_list
    flow.async_show_form = lambda **kwargs: kwargs

    form = asyncio.run(flow.async_step_Bambu_Lan(None))

    assert form["step_id"] == "Bambu_Lan"
    defaults = {
        str(key): key.default()
        for key in form["data_schema"].schema
        if str(key) in ("host", "serial", "access_code")
    }
    assert defaults == {
        "host": "192.0.2.1",
        "serial": "WANTED",
        "access_code": "87654321",
    }
    flow.hass.config_entries.async_update_entry.assert_not_called()


@FLOWS
@pytest.mark.parametrize(
    "device_list", [[WANTED, OTHER], [OTHER, WANTED]], ids=["first", "last"]
)
def test_matching_printer_is_used_whatever_its_position(submit, build, device_list):
    flow, result = submit(build, device_list)

    assert result == {"type": "create_entry"}
    if build is _add_flow:
        assert flow.async_create_entry.call_args.kwargs["title"] == "WANTED"
    else:
        update = flow.hass.config_entries.async_update_entry.call_args.kwargs
        assert update["title"] == "WANTED"
        assert update["options"]["name"] == "Wanted printer"


@FLOWS
@pytest.mark.parametrize("step", ["Lan", "Bambu_Lan"])
@pytest.mark.parametrize("cards_enabled", [False, True])
def test_cards_option_is_in_advanced_and_persisted(
    monkeypatch, build, step, cards_enabled
):
    client = MagicMock(try_connection=AsyncMock(return_value=0))
    client.get_device.return_value.info.ip_address = "192.0.2.1"
    monkeypatch.setattr(config_flow, "BambuClient", lambda config: client)

    async def run_in_executor(func, *args):
        return func(*args)

    flow = build()
    flow.hass = MagicMock()
    flow.hass.async_add_executor_job = run_in_executor
    flow.hass.config_entries.async_reload = AsyncMock()
    flow._bambu_cloud = MagicMock(username="u_1", auth_token="token")
    flow._bambu_cloud.get_device_list.return_value = [WANTED]
    flow._show_existing = False
    flow.async_show_form = lambda **kwargs: kwargs
    flow.async_create_entry = MagicMock(return_value={"type": "create_entry"})
    if build is _options_flow:
        flow._config_entry.options["register_cards"] = not cards_enabled

    captured_sections = []
    original_section = config_flow.section

    def capture_section(schema, options):
        captured_sections.append(schema)
        return original_section(schema, options)

    monkeypatch.setattr(config_flow, "section", capture_section)
    run_step = getattr(flow, f"async_step_{step}")
    form = asyncio.run(run_step())
    assert "register_cards" not in [str(key) for key in form["data_schema"].schema]
    cards_key = next(
        key for key in captured_sections[-1].schema if str(key) == "register_cards"
    )
    assert cards_key.default() is (True if build is _add_flow else not cards_enabled)

    user_input = {
        **USER_INPUT,
        "host": "192.0.2.1",
        "serial": "WANTED",
        "advanced": {**USER_INPUT["advanced"], "register_cards": cards_enabled},
    }
    client.try_connection.return_value = -1
    asyncio.run(run_step(user_input.copy()))
    cards_key = next(
        key for key in captured_sections[-1].schema if str(key) == "register_cards"
    )
    assert cards_key.default() is cards_enabled

    client.try_connection.return_value = 0
    assert asyncio.run(run_step(user_input.copy())) == {"type": "create_entry"}
    if build is _add_flow:
        options = flow.async_create_entry.call_args.kwargs["options"]
    else:
        options = flow.hass.config_entries.async_update_entry.call_args.kwargs[
            "options"
        ]
    assert options["register_cards"] is cards_enabled
