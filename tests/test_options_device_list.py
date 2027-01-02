"""Optional reconfigure flow checks: run in a Home Assistant Python environment.

The lightweight pybambu CI suite does not install Home Assistant, so these
tests skip when it is absent.

Reconfiguring offers a saved account only while its login works. The cloud can
still refuse the device list after that, so that path must abort cleanly.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

pytest.importorskip("homeassistant")

from custom_components.bambu_lab import config_flow
from custom_components.bambu_lab.config_flow import BambuOptionsFlowHandler

PRINTER = {"dev_id": "SERIAL1", "name": "X1C", "dev_access_code": "12345678"}
USER_INPUT = {
    "host": "",
    "skip_local_mqtt": True,
    "access_code": "12345678",
    "enable_model_cache": True,
    "timelapse_cache": "thumbnails",
    "usage_hours": "0",
    "advanced": {"disable_ssl_verify": False, "enable_firmware_update": False},
}


@pytest.fixture
def make_flow(monkeypatch):
    def _make(device_list):
        cloud = MagicMock(username="u_1", auth_token="token")
        cloud.get_device_list.return_value = device_list
        cloud.test_authentication.return_value = device_list is not None
        monkeypatch.setattr(config_flow, "BambuCloud", lambda *args: cloud)

        client = MagicMock(try_connection=AsyncMock(return_value=0))
        client.get_device.return_value.info.ip_address = "192.0.2.1"
        monkeypatch.setattr(config_flow, "BambuClient", lambda config: client)

        async def run_in_executor(func, *args):
            return func(*args)

        entry = SimpleNamespace(
            entry_id="printer",
            data={"serial": "SERIAL1", "device_type": "X1C"},
            options={
                "region": "Europe",
                "email": "user@example.com",
                "username": "u_1",
                "auth_token": "token",
            },
        )
        flow = BambuOptionsFlowHandler(entry)
        flow.hass = MagicMock()
        flow.hass.async_add_executor_job = run_in_executor
        flow.hass.config_entries.async_reload = AsyncMock()
        flow.hass.config_entries.async_entries.return_value = [entry]
        flow._ams_heater_choices = lambda: []
        return flow

    return _make


def test_choosing_a_saved_account_with_an_expired_login_aborts(make_flow):
    flow = make_flow(None)

    async def run():
        await flow.async_step_init(None)
        return await flow.async_step_init({"printer_mode": "user@example.com"})

    assert asyncio.run(run())["reason"] == "device_list_failed"


def test_device_list_failing_on_submit_aborts_without_saving(make_flow):
    flow = make_flow(None)

    result = asyncio.run(flow.async_step_Bambu_Lan(dict(USER_INPUT)))

    assert result["reason"] == "device_list_failed"
    flow.hass.config_entries.async_update_entry.assert_not_called()


def test_working_saved_account_reaches_the_printer_form(make_flow):
    flow = make_flow([PRINTER])

    async def run():
        await flow.async_step_init(None)
        return await flow.async_step_init({"printer_mode": "user@example.com"})

    assert asyncio.run(run())["step_id"] == "Bambu_Lan"


def test_timelapse_cache_is_offered_as_four_selections(make_flow):
    flow = make_flow([PRINTER])

    form = asyncio.run(flow.async_step_Bambu_Lan(None))
    selector = form["data_schema"].schema["timelapse_cache"]

    assert selector.config["mode"] == "dropdown"
    assert [option["value"] for option in selector.config["options"]] == [
        "none",
        "thumbnails",
        "latest_cleanup",
        "latest_keep",
    ]


@pytest.mark.parametrize(
    ("legacy_count", "expected"),
    [("0", "none"), ("5", "latest_cleanup"), ("-1", "latest_keep")],
)
def test_legacy_timelapse_count_selects_equivalent_mode(
    make_flow, legacy_count, expected
):
    flow = make_flow([PRINTER])
    flow._config_entry.options["timelapse_cache_count"] = legacy_count

    form = asyncio.run(flow.async_step_Bambu_Lan(None))
    marker = next(
        marker for marker in form["data_schema"].schema if marker == "timelapse_cache"
    )

    assert marker.default() == expected


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("none", (False, False, False)),
        ("thumbnails", (True, False, False)),
        ("latest_cleanup", (True, True, True)),
        ("latest_keep", (True, True, False)),
    ],
)
def test_timelapse_cache_selection_is_written_as_settings(make_flow, mode, expected):
    flow = make_flow([PRINTER])
    user_input = {**USER_INPUT, "timelapse_cache": mode}

    asyncio.run(flow.async_step_Bambu_Lan(user_input))

    options = flow.hass.config_entries.async_update_entry.call_args.kwargs["options"]
    assert options["enable_timelapse_cache"] is expected[0]
    assert options["enable_download_latest_timelapse"] is expected[1]
    assert options["enable_automatic_timelapse_cleanup"] is expected[2]
    assert "download_latest_timelapse_enabled" not in options


def test_legacy_latest_timelapse_setting_is_accepted_and_replaced(make_flow):
    flow = make_flow([PRINTER])
    flow._config_entry.options["enable_timelapse_cache"] = True
    flow._config_entry.options["download_latest_timelapse_enabled"] = True
    user_input = {
        key: value for key, value in USER_INPUT.items() if key != "timelapse_cache"
    }
    user_input["download_latest_timelapse_enabled"] = True

    asyncio.run(flow.async_step_Bambu_Lan(user_input))

    options = flow.hass.config_entries.async_update_entry.call_args.kwargs["options"]
    assert options["enable_download_latest_timelapse"] is True
    assert options["enable_automatic_timelapse_cleanup"] is False
    assert "download_latest_timelapse_enabled" not in options


def _offered_modes(form):
    selector = form["data_schema"].schema["printer_mode"]
    return [option["value"] for option in selector.config["options"]]


def _default_mode(form):
    marker = next(iter(form["data_schema"].schema))
    return marker.default()


def test_expired_saved_login_is_not_offered_and_asks_to_log_in(make_flow):
    flow = make_flow(None)

    form = asyncio.run(flow.async_step_init(None))

    assert form["errors"] == {"base": "saved_login_failed"}
    assert "user@example.com" not in _offered_modes(form)
    assert _default_mode(form) == "bambu"


def test_working_saved_login_is_offered_without_an_error(make_flow):
    flow = make_flow([PRINTER])

    form = asyncio.run(flow.async_step_init(None))

    assert form["errors"] == {}
    assert "user@example.com" in _offered_modes(form)
    assert _default_mode(form) == "user@example.com"


def test_lan_entry_without_a_saved_login_shows_no_error(make_flow):
    flow = make_flow(None)
    flow._config_entry.options.update(
        {"region": "", "email": "", "username": "", "auth_token": ""}
    )

    form = asyncio.run(flow.async_step_init(None))

    assert form["errors"] == {}
    assert _default_mode(form) == "lan"


@pytest.mark.parametrize(
    ("saved_name", "expected"), [("", "X1C-SERIAL1"), ("Workshop", "Workshop")]
)
def test_lan_reconfigure_names_a_printer_saved_without_a_name(
    make_flow, saved_name, expected
):
    # LAN setups made before v2.2.17 saved an empty name (issue #2429).
    flow = make_flow([PRINTER])
    flow._config_entry.options["name"] = saved_name
    flow.hass.config_entries.async_reload = AsyncMock()
    config_flow.BambuClient(None).get_device.return_value.info.device_type = "X1C"

    asyncio.run(
        flow.async_step_Lan(
            {**USER_INPUT, "host": "192.0.2.1", "skip_local_mqtt": False}
        )
    )

    update = flow.hass.config_entries.async_update_entry.call_args.kwargs
    assert update["options"]["name"] == expected
