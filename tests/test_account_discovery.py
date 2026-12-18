"""Offline coverage for offering (or, opted in, adding) the printers on a Bambu account."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytest.importorskip("homeassistant")
from homeassistant.config_entries import SOURCE_INTEGRATION_DISCOVERY
from homeassistant.data_entry_flow import FlowResultType

from custom_components.bambu_lab import account_discovery
from custom_components.bambu_lab.account_discovery import (
    async_check_account,
    discovery_info,
)
from custom_components.bambu_lab.config_flow import (
    BambuLabFlowHandler,
    BambuOptionsFlowHandler,
)

ACCOUNT = {
    "region": "AsiaPacific",
    "email": "user@example.invalid",
    "username": "u_1",
    "auth_token": "token",
}


def entry(serial, account="u_1", unique_id=None):
    options = {
        **ACCOUNT,
        "username": account,
        "name": serial,
        "access_code": "x",
        "signed": "kept-out",
    }
    return SimpleNamespace(
        entry_id=f"id-{serial}",
        data={"serial": serial},
        options=options,
        unique_id=unique_id,
    )


def hass_with(entries):
    hass = MagicMock()

    async def executor(fn, *args):
        return await asyncio.to_thread(fn, *args)

    hass.async_add_executor_job = AsyncMock(side_effect=executor)
    hass.config_entries.async_entries.return_value = entries
    hass.config_entries.flow.async_init = AsyncMock()
    return hass


DEVICES = [
    {
        "dev_id": "X2D-SERIAL",
        "name": "X2D",
        "dev_product_name": "X2D",
        "dev_access_code": "x2d-code",
    },
    {
        "dev_id": "NEW-SERIAL",
        "name": "P2S",
        "dev_product_name": "P2S",
        "dev_access_code": "new-code",
    },
]


def test_new_account_printer_starts_a_discovery_flow_with_only_account_options():
    async def run():
        owner = entry("X2D-SERIAL")
        hass = hass_with([owner, entry("A1-SERIAL")])
        cloud = MagicMock()
        cloud.get_device_list.return_value = DEVICES
        with (
            patch.object(account_discovery.ir, "async_create_issue") as create,
            patch.object(account_discovery.ir, "async_delete_issue") as delete,
        ):
            await async_check_account(hass, owner, cloud)
        hass.config_entries.flow.async_init.assert_awaited_once()
        args, kwargs = hass.config_entries.flow.async_init.call_args
        assert kwargs["context"] == {"source": SOURCE_INTEGRATION_DISCOVERY}
        assert kwargs["data"] == {
            "auto_add": False,
            "serial": "NEW-SERIAL",
            "name": "P2S",
            "dev_product_name": "P2S",
            "access_code": "new-code",
            "account": ACCOUNT,
        }
        # The A1 left the account: flagged, not removed. The X2D is still bound.
        assert [c.args[2] for c in create.call_args_list] == [
            "printer_not_on_account_A1-SERIAL"
        ]
        assert [c.args[2] for c in delete.call_args_list] == [
            "printer_not_on_account_X2D-SERIAL"
        ]

    asyncio.run(run())


def test_ignored_or_unavailable_does_nothing():
    async def run():
        owner = entry("X2D-SERIAL")
        ignored = SimpleNamespace(
            entry_id="ignored", data={}, options={}, unique_id="NEW-SERIAL"
        )
        hass = hass_with([owner, ignored])
        cloud = MagicMock()
        cloud.get_device_list.return_value = DEVICES
        with (
            patch.object(account_discovery.ir, "async_create_issue"),
            patch.object(account_discovery.ir, "async_delete_issue"),
        ):
            await async_check_account(hass, owner, cloud)
            hass.config_entries.flow.async_init.assert_not_awaited()
            cloud.get_device_list.return_value = None
            await async_check_account(hass, owner, cloud)
        hass.config_entries.flow.async_init.assert_not_awaited()

    asyncio.run(run())


def flow_for(entries):
    flow = BambuLabFlowHandler()
    flow.hass = hass_with(entries)
    flow.context = {"source": SOURCE_INTEGRATION_DISCOVERY}
    flow.async_set_unique_id = AsyncMock()
    flow._abort_if_unique_id_configured = MagicMock()
    return flow


def test_discovery_flow_asks_before_adding_and_then_creates_a_cloud_mode_entry():
    async def run():
        flow = flow_for([entry("X2D-SERIAL")])
        client = MagicMock()
        client.try_connection = AsyncMock(return_value=0)
        client.get_device.return_value.info.ip_address = "192.168.0.50"
        info = discovery_info(entry("X2D-SERIAL"), DEVICES[1])
        with patch(
            "custom_components.bambu_lab.config_flow.BambuClient", return_value=client
        ) as make_client:
            result = await flow.async_step_integration_discovery(info)
            # Nothing is added (or contacted) until someone presses Add.
            assert result["type"] == FlowResultType.FORM
            assert result["step_id"] == "account_printer"
            assert result["description_placeholders"]["name"] == "P2S"
            make_client.assert_not_called()
            result = await flow.async_step_account_printer({})
        assert result["type"] == FlowResultType.CREATE_ENTRY
        assert result["title"] == "NEW-SERIAL"
        assert result["data"] == {"device_type": "P2S", "serial": "NEW-SERIAL"}
        options = result["options"]
        assert options["local_mqtt"] is False and options["host"] == "192.168.0.50"
        assert options["access_code"] == "new-code" and options["name"] == "P2S"
        assert {k: options[k] for k in ACCOUNT} == ACCOUNT
        assert "signed" not in options and "account_login_reservation" not in options
        assert options["auto_add_account_printers"] is False
        flow.async_set_unique_id.assert_awaited_once_with("NEW-SERIAL")

    asyncio.run(run())


def test_opted_in_account_adds_new_printers_without_asking():
    async def run():
        owner = entry("X2D-SERIAL")
        other = entry("A1-SERIAL")
        other.options["auto_add_account_printers"] = True
        hass = hass_with([owner, other])
        cloud = MagicMock()
        cloud.get_device_list.return_value = DEVICES
        with (
            patch.object(account_discovery.ir, "async_create_issue"),
            patch.object(account_discovery.ir, "async_delete_issue"),
        ):
            await async_check_account(hass, owner, cloud)
        info = hass.config_entries.flow.async_init.call_args.kwargs["data"]
        assert info["auto_add"] is True

        flow = flow_for([owner, other])
        client = MagicMock()
        client.try_connection = AsyncMock(return_value=0)
        client.get_device.return_value.info.ip_address = ""
        with patch(
            "custom_components.bambu_lab.config_flow.BambuClient", return_value=client
        ):
            result = await flow.async_step_integration_discovery(info)
        assert result["type"] == FlowResultType.CREATE_ENTRY
        assert result["options"]["auto_add_account_printers"] is True

    asyncio.run(run())


def test_another_account_opting_in_does_not_count():
    owner = entry("X2D-SERIAL")
    stranger = entry("OTHER-SERIAL", account="u_2")
    stranger.options["auto_add_account_printers"] = True
    assert not account_discovery.auto_add_enabled(hass_with([owner, stranger]), "u_1")
    assert not account_discovery.auto_add_enabled(hass_with([stranger]), None)


def test_options_step_saves_the_opt_in_on_every_printer_of_the_account():
    async def run():
        first, second = entry("X2D-SERIAL"), entry("A1-SERIAL")
        stranger = entry("OTHER-SERIAL", account="u_2")
        hass = hass_with([first, second, stranger])
        flow = BambuOptionsFlowHandler(first)
        flow.hass = hass
        result = await flow.async_step_account_printers(None)
        assert result["type"] == FlowResultType.FORM
        result = await flow.async_step_account_printers(
            {"auto_add_account_printers": True}
        )
        assert result["type"] == FlowResultType.CREATE_ENTRY
        updated = {
            c.args[0].entry_id: c.kwargs["options"]["auto_add_account_printers"]
            for c in hass.config_entries.async_update_entry.call_args_list
        }
        assert updated == {"id-X2D-SERIAL": True, "id-A1-SERIAL": True}

    asyncio.run(run())


def test_discovery_flow_aborts_for_a_configured_printer_or_missing_sign_in():
    async def run():
        flow = flow_for([entry("NEW-SERIAL")])
        result = await flow.async_step_integration_discovery(
            discovery_info(entry("X2D-SERIAL"), DEVICES[1])
        )
        assert (
            result["type"] == FlowResultType.ABORT
            and result["reason"] == "already_configured"
        )
        flow = flow_for([])
        info = discovery_info(entry("X2D-SERIAL"), DEVICES[1])
        info["account"].pop("auth_token")
        result = await flow.async_step_integration_discovery(info)
        assert result["type"] == FlowResultType.ABORT

    asyncio.run(run())


def test_discovery_handed_to_another_entry_on_the_same_account_when_its_owner_unloads():
    first, second, other_account = (
        entry("X2D-SERIAL"),
        entry("A1-SERIAL"),
        entry("P1-SERIAL", account="u_2"),
    )
    entries = {e.entry_id: e for e in (first, second, other_account)}
    unloads = {}
    for e in entries.values():
        e.async_on_unload = lambda fn, e=e: unloads.setdefault(e.entry_id, []).append(
            fn
        )
        e.async_create_background_task = MagicMock(
            side_effect=lambda hass, coro, name: coro.close()
        )
    hass = MagicMock()
    hass.data = {account_discovery.DOMAIN: {e: MagicMock() for e in entries}}
    hass.config_entries.async_get_entry.side_effect = entries.get
    with patch.object(
        account_discovery, "async_track_time_interval", return_value=MagicMock()
    ) as track:
        account_discovery.start_account_discovery(hass, first, MagicMock())
        account_discovery.start_account_discovery(hass, second, MagicMock())
        assert hass.data[account_discovery._KEY] == {"u_1": "id-X2D-SERIAL"}
        del hass.data[account_discovery.DOMAIN]["id-X2D-SERIAL"]
        for fn in unloads["id-X2D-SERIAL"]:
            fn()
        assert hass.data[account_discovery._KEY] == {"u_1": "id-A1-SERIAL"}
        assert track.call_count == 2
        second.async_create_background_task.assert_not_called()


def test_remove_entry_deletes_its_printer_left_account_issue():
    from unittest.mock import MagicMock, patch

    from custom_components.bambu_lab import async_remove_entry

    async def run():
        hass = MagicMock()
        removed = SimpleNamespace(
            entry_id="id-A1", options={}, data={"serial": "A1-SERIAL"}
        )
        with (
            patch("custom_components.bambu_lab._is_printer_entry", return_value=False),
            patch(
                "custom_components.bambu_lab.issue_registry.async_delete_issue"
            ) as delete,
        ):
            await async_remove_entry(hass, removed)
        assert [c.args[2] for c in delete.call_args_list] == [
            "printer_not_on_account_A1-SERIAL"
        ]

    asyncio.run(run())
