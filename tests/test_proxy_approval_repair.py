"""Approving or disallowing a discovered MQTT payload processor proxy.

A discovered domain is not called until it is in the trusted processors store. The
repair flow behind the new_mqtt_proxy issue records that decision and clears the
issue. The store lives on the event loop's disk-backed Store, so the decision
helpers are stubbed. Run in a Home Assistant Python environment; skips when Home
Assistant is absent.
"""

import asyncio

import pytest

pytest.importorskip("homeassistant")
pytest.importorskip("probatio")

from custom_components.bambu_lab import repairs
from custom_components.bambu_lab.payload_processors import issue_id_for_proxy


def _flow_with(data=None):
    """A ProxyApprovalRepairFlow with the issue's data."""
    return repairs.ProxyApprovalRepairFlow(data or {"proxy_domain": "aaa"})


def _recording(monkeypatch, decision):
    """Record what the flow's decision resolves to."""
    monkeypatch.setattr(repairs, "record_processor_decision", decision)


def test_approving_records_the_domain(monkeypatch):
    decisions = []

    async def record(hass, proxy_domain, trusted):
        decisions.append((proxy_domain, trusted))

    _recording(monkeypatch, record)

    async def run():
        flow = _flow_with()
        result = await flow.async_step_init({"decision": "allow"})
        assert result["type"] == "create_entry"

    asyncio.run(run())
    assert decisions == [("aaa", True)]


def test_disallowing_records_the_domain(monkeypatch):
    decisions = []

    async def record(hass, proxy_domain, trusted):
        decisions.append((proxy_domain, trusted))

    _recording(monkeypatch, record)

    async def run():
        flow = _flow_with()
        result = await flow.async_step_init({"decision": "disallow"})
        assert result["type"] == "create_entry"

    asyncio.run(run())
    assert decisions == [("aaa", False)]


def test_record_processor_decision_updates_the_domain(monkeypatch):
    """The domain's decision is set in the store, keeping the other domains."""
    import custom_components.bambu_lab.payload_processors as pp

    saved = []

    class _Store:
        async def async_save(self, data):
            saved.append(data)

    class _FakeHass:
        data = {}

    monkeypatch.setattr(pp, "PROCESSOR_STORE", _Store())
    monkeypatch.setattr(
        pp, "DECISIONS", {"aaa": "allowed", "bbb": "allowed", "ccc": "blocked"}
    )

    async def run():
        hass = _FakeHass()
        await pp.record_processor_decision(hass, "aaa", trusted=False)
        await pp.record_processor_decision(hass, "ccc", trusted=True)

    asyncio.run(run())
    # First decision blocks aaa, second allows ccc. Each saves the whole mapping;
    # neither touches the other domains.
    assert saved == [
        {"processors": {"aaa": "blocked", "bbb": "allowed", "ccc": "blocked"}},
        {"processors": {"aaa": "blocked", "bbb": "allowed", "ccc": "allowed"}},
    ]


def test_the_form_asks_for_a_decision():
    async def run():
        flow = _flow_with()

        result = await flow.async_step_init()

        assert result["type"] == "form"
        assert result["step_id"] == "init"
        assert result["description_placeholders"] == {"proxy_domain": "aaa"}

    asyncio.run(run())


def test_the_issue_id_names_the_proxy_domain():
    assert issue_id_for_proxy("aaa") == "new_mqtt_proxy_aaa"


def test_a_flow_is_created_for_the_issue():
    async def run():
        flow = await repairs.async_create_fix_flow(
            None, "new_mqtt_proxy_aaa", {"proxy_domain": "aaa"}
        )

        assert isinstance(flow, repairs.ProxyApprovalRepairFlow)
        assert flow.data == {"proxy_domain": "aaa"}

    asyncio.run(run())
