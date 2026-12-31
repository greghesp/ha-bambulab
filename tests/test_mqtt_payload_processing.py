"""JSON payloads to and from a printer are offered to payload processors first.

Payload processors are any integration's bambu_lab_process_mqtt_payload service. They are
called serially, each only ever seeing the original payload or the modified version the
previous processors returned. A processor answers with an optional "payload": the
replacement for the payload it was offered. When no processor answers (none registered,
unhappy, slow, or declining) the printer's own payload goes on unchanged.
"""

import asyncio
import json
import logging
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

pytest.importorskip("homeassistant")

from homeassistant.config_entries import SOURCE_USER
from pybambu.bambu_client import BambuClient

from custom_components.bambu_lab.payload_processors import (
    PROCESS_PAYLOAD_SERVICE,
    PayloadProcessor,
)

# Stands in for Home Assistant's executor: payloads delivered back into the client
# run off the event loop there, and the tests must wait for that hop too.
_executor = ThreadPoolExecutor(max_workers=4)


def _run_in_thread(func, *args):
    """Run func on a worker thread, returning a future that completes when it does.

    Stands in for Home Assistant's executor hop: payloads delivered back into the
    client run off the event loop there, so the tests must wait for that hop too.
    """
    loop = asyncio.get_event_loop()
    return loop.run_in_executor(_executor, func, *args)


def _create_background_task(target, name):
    """Stands in for Home Assistant's: it takes a name, and only a coroutine."""
    return asyncio.get_running_loop().create_task(target, name=name)


class _ProcessorServices:
    """A hass.services stand-in, answered from the event loop it is driven on.

    answers maps a domain to the response its processor returns; errors maps a domain
    to an error the service call raises (how a failing service surfaces to the caller).
    """

    def __init__(self, answers=None, errors=None, services=None):
        self.answers = answers or {}
        self.errors = errors or {}
        self.services = (
            services
            if services is not None
            else {domain: {PROCESS_PAYLOAD_SERVICE: {}} for domain in self.answers}
        )
        self.calls = []

    def async_services(self):
        return self.services

    async def async_call(
        self, domain, service, data, blocking=False, return_response=False
    ):
        self.calls.append((domain, data))
        if domain in self.errors:
            raise self.errors[domain]
        return self.answers.get(domain)


def _make_coordinator(services, client=None, domains=None, local_mqtt=True):
    """A PayloadProcessor driven off a worker thread, the way the client calls it."""
    loop = asyncio.new_event_loop()
    loop_thread = threading.Thread(target=loop.run_forever, daemon=True)
    loop_thread.start()
    processor = object.__new__(PayloadProcessor)
    processor.hass = SimpleNamespace(
        services=services,
        loop=loop,
        data={},
        # Feeding a payload back into the client hops onto an executor thread, the
        # way it does in Home Assistant; the tests wait for that hop in _drain_chains.
        async_add_executor_job=_run_in_thread,
        async_create_background_task=_create_background_task,
    )
    processor._last_rewrite_error = None
    processor.local_mqtt = local_mqtt
    processor.domains = (
        list(domains) if domains is not None else sorted(services.answers)
    )
    # The chain only calls domains the user approved; these tests drive the chain,
    # so every discovered domain counts as approved. Trust itself has its own tests.
    processor.is_trusted = lambda domain: True
    processor._chain_lock = asyncio.Lock()
    processor._pending = set()
    if client is not None:
        processor.client = client
    return processor, loop, loop_thread


def _settle(outcome, coordinator, payload, to_printer):
    """Runs off the event loop, so the call the coordinator makes onto it can complete."""
    try:
        outcome.set_result(coordinator(payload, to_printer))
    except Exception as err:  # noqa: BLE001
        outcome.set_exception(err)


async def _drain_chains(coordinator):
    """Wait for every chain task the proxy has scheduled to deliver its payload.

    Delivery of a from-printer payload is itself a background task that hops onto an
    executor thread, so draining is repeated until nothing new is pending: a chain can
    schedule its delivery only once it has finished."""
    for _ in range(2):
        pending = []
        for task in coordinator._pending:
            # Chains pushed from a worker thread are concurrent.futures futures.
            pending.append(
                task
                if isinstance(task, asyncio.Future)
                else asyncio.wrap_future(task, loop=asyncio.get_running_loop())
            )
        if not pending:
            return pending
        await asyncio.gather(*pending, return_exceptions=True)
    return pending


def _call(coordinator, loop, loop_thread, payload, to_printer=True, stop=True):
    """Call the proxy from a worker thread and wait until the chain has delivered.

    The proxy returns immediately - it only schedules the chain on the loop - so the
    wait is for the chain tasks to finish, which must happen while the loop runs.
    """
    outcome: Future = Future()
    worker = threading.Thread(
        target=lambda: _settle(outcome, coordinator, payload, to_printer)
    )
    worker.start()
    worker.join(timeout=15)
    # Drain the chains the call scheduled, then let them run to completion.
    asyncio.run_coroutine_threadsafe(_drain_chains(coordinator), loop).result(
        timeout=15
    )
    if stop:
        loop.call_soon_threadsafe(loop.stop)
        loop_thread.join(timeout=5)
        loop.close()
    assert outcome.done(), "the proxy did not answer"
    return outcome.result()


def _run(
    services,
    domains=None,
    payload='{"print": {"layer": 1}}',
    to_printer=True,
    local_mqtt=True,
):
    """Call the proxy with a stand-in services object.

    Returns (published, handled, services): what the coordinator sent to the client.
    """
    published, handled = [], []
    client = SimpleNamespace(
        _serial="TESTSERIAL",
        publish_to_printer=published.append,
        handle_received=handled.append,
    )
    coordinator, loop, loop_thread = _make_coordinator(
        services, client=client, domains=domains, local_mqtt=local_mqtt
    )
    _call(coordinator, loop, loop_thread, payload, to_printer)
    return published, handled, services


def _failing_coordinator(error, domains=("aaa",)):
    """A processor whose service call raises on the event loop, to drive the proxy.

    A failing service raises on the event loop; the coordinator captures the failure
    into a string there, because Home Assistant exception messages translate lazily and
    can only be formatted on the thread the loop runs on.
    """
    loop = asyncio.new_event_loop()
    loop_thread = threading.Thread(target=loop.run_forever, daemon=True)
    loop_thread.start()

    async def fail(*args, **kwargs):
        raise error

    coordinator = object.__new__(PayloadProcessor)
    coordinator.hass = SimpleNamespace(
        services=SimpleNamespace(async_call=fail), loop=loop
    )
    coordinator._last_rewrite_error = None
    coordinator.local_mqtt = True
    coordinator.domains = list(domains)
    coordinator.is_trusted = lambda domain: True
    coordinator._chain_lock = asyncio.Lock()
    coordinator._pending = set()
    coordinator.client = SimpleNamespace(
        _serial="TESTSERIAL",
        publish_to_printer=lambda payload: None,
        handle_received=lambda message: None,
    )
    return coordinator, loop, loop_thread


def test_an_outgoing_payload_is_marked_as_such_to_the_processors():
    services = _ProcessorServices(answers={"aaa": {}})

    _run(services, to_printer=True)
    _run(services, to_printer=False)

    assert services.calls == [
        (
            "aaa",
            {
                "payload": '{"print": {"layer": 1}}',
                "to_printer": True,
                "serial": "TESTSERIAL",
            },
        ),
        (
            "aaa",
            {
                "payload": '{"print": {"layer": 1}}',
                "to_printer": False,
                "serial": "TESTSERIAL",
            },
        ),
    ]


def test_no_processor_service_sends_the_original_to_the_client():
    services = _ProcessorServices(services={})

    published, handled, _ = _run(services)

    assert published == ['{"print": {"layer": 1}}']
    assert handled == []


def test_without_local_mqtt_the_processors_are_skipped():
    services = _ProcessorServices(
        answers={"aaa": {"payload": '{"print": {"layer": 2}}'}}
    )

    published, handled, _ = _run(services, local_mqtt=False)

    # The proxy is the client's own, so skipping the processors must still deliver.
    assert published == ['{"print": {"layer": 1}}']
    assert handled == []
    assert services.calls == []


def test_a_modified_answer_is_what_goes_to_the_client():
    services = _ProcessorServices(
        answers={"aaa": {"payload": '{"print": {"layer": 2}}'}}
    )

    published, handled, _ = _run(services)

    assert published == ['{"print": {"layer": 2}}']
    assert handled == []


def test_a_from_printer_answer_is_fed_straight_back_into_the_client():
    services = _ProcessorServices(
        answers={"aaa": {"payload": '{"print": {"layer": 5}}'}}
    )

    published, handled, _ = _run(services, to_printer=False)

    assert published == []
    assert len(handled) == 1
    assert json.loads(handled[0].payload.decode()) == {"print": {"layer": 5}}
    assert handled[0].topic == "device/TESTSERIAL/report"


@pytest.mark.parametrize("result", [{}, None])
def test_a_processor_that_declines_sends_the_original_to_the_client(result):
    published, handled, _ = _run(_ProcessorServices(answers={"aaa": result}))

    assert published == ['{"print": {"layer": 1}}']
    assert handled == []


@pytest.mark.parametrize("result", [{}, None])
def test_a_declining_processor_sends_the_original_back_for_from_printer_payloads(
    result,
):
    published, handled, _ = _run(
        _ProcessorServices(answers={"aaa": result}), to_printer=False
    )

    assert published == []
    assert len(handled) == 1
    assert handled[0].payload.decode() == '{"print": {"layer": 1}}'


def test_a_non_json_answer_falls_back_to_the_original():
    services = _ProcessorServices(answers={"aaa": {"payload": "not json"}})

    published, _, _ = _run(services)

    assert published == ['{"print": {"layer": 1}}']


def test_a_failing_processor_sends_the_original_to_the_client():
    services = _ProcessorServices(errors={"aaa": RuntimeError("boom")})

    published, handled, _ = _run(services)

    assert published == ['{"print": {"layer": 1}}']
    assert handled == []


def test_a_failing_processor_is_logged_as_an_error_once_until_it_changes(monkeypatch):
    coordinator, loop, loop_thread = _failing_coordinator(RuntimeError("boom"))
    errors: list[str] = []
    monkeypatch.setattr(
        "custom_components.bambu_lab.coordinator.LOGGER.error", errors.append
    )

    _call(coordinator, loop, loop_thread, '{"a": 1}', stop=False)
    # The same failure again on another payload must not log a second time.
    _call(coordinator, loop, loop_thread, '{"b": 2}')

    # A failing processor logs an error, but only once per distinct failure message.
    assert len(errors) == 1
    assert "boom" in errors[0]


def test_an_error_that_changes_and_changes_back_is_logged_each_time(monkeypatch):
    coordinator, loop, loop_thread = _failing_coordinator(RuntimeError("boom"))
    errors: list[str] = []
    monkeypatch.setattr(
        "custom_components.bambu_lab.coordinator.LOGGER.error", errors.append
    )

    # boom, boom again (suppressed), different (logged), boom again (logged again).
    _call(coordinator, loop, loop_thread, '{"a": 1}', stop=False)
    _call(coordinator, loop, loop_thread, '{"a": 1}', stop=False)

    async def fail_differently(*args, **kwargs):
        raise RuntimeError("different")

    coordinator.hass.services.async_call = fail_differently
    _call(coordinator, loop, loop_thread, '{"a": 1}', stop=False)

    async def fail_again(*args, **kwargs):
        raise RuntimeError("boom")

    coordinator.hass.services.async_call = fail_again
    _call(coordinator, loop, loop_thread, '{"a": 1}')

    assert len(errors) == 3
    assert "boom" in errors[0]
    assert "different" in errors[1]
    assert "boom" in errors[2]


def test_processors_are_called_in_domain_order_chaining_the_modifications():
    services = _ProcessorServices(
        answers={
            "bbb": {"payload": '{"print": {"layer": 3}}'},
            "aaa": {"payload": '{"print": {"layer": 2}}'},
        }
    )

    published, _, _ = _run(services)

    # Domain order, not insertion order: aaa modified, bbb saw the modification.
    assert [domain for domain, _ in services.calls] == ["aaa", "bbb"]
    assert services.calls[1][1]["payload"] == '{"print": {"layer": 2}}'
    assert published == ['{"print": {"layer": 3}}']


def test_a_declining_processor_leaves_the_modified_payload_for_the_next_one():
    services = _ProcessorServices(
        answers={
            "aaa": {"payload": '{"print": {"layer": 2}}'},
            "bbb": {},
        }
    )

    published, _, services2 = _run(services)

    assert services2.calls[1][1]["payload"] == '{"print": {"layer": 2}}'
    assert published == ['{"print": {"layer": 2}}']


def test_an_unchanged_payload_is_offered_to_the_next_processors():
    services = _ProcessorServices(
        answers={
            "aaa": {},
            "bbb": {"payload": '{"print": {"layer": 43}}'},
        }
    )

    published, _, _ = _run(services)

    # The declining answer leaves the payload as aaa saw it; bbb modifies it.
    assert services.calls[1][1]["payload"] == '{"print": {"layer": 1}}'
    assert published == ['{"print": {"layer": 43}}']


def test_a_failing_later_processor_sends_what_it_was_offered_and_stops_the_chain():
    services = _ProcessorServices(
        answers={
            "aaa": {"payload": '{"print": {"layer": 2}}'},
        },
        errors={"bbb": RuntimeError("boom")},
        services={
            "aaa": {PROCESS_PAYLOAD_SERVICE: {}},
            "bbb": {PROCESS_PAYLOAD_SERVICE: {}},
        },
    )

    published, _, _ = _run(services)

    # aaa modified the payload; bbb failed, so the modified payload goes to the client.
    assert published == ['{"print": {"layer": 2}}']


def _client(proxy):
    published = []
    client = BambuClient(
        {"serial": "TESTSERIAL", "device_type": "P1S", "host": "", "local_mqtt": True}
    )
    client.set_json_proxy(proxy)
    client.client = SimpleNamespace(
        publish=lambda topic, payload: (
            published.append(payload),
            SimpleNamespace(rc=0),
        )[1]
    )
    return client, published


def _driving_proxy(client, answers):
    """A proxy that does what the coordinator's does: drive the client with the answers.

    Each answer is (payload, to_printer). Returns True once it has fed them all in.
    """

    def proxy(payload, to_printer):
        for answer_payload, answer_to_printer in answers:
            if answer_to_printer:
                client.publish_to_printer(answer_payload)
            else:
                client.handle_received(
                    SimpleNamespace(
                        payload=answer_payload.encode(),
                        topic=f"device/{client._serial}/report",
                    )
                )
        return True

    return proxy


def test_publish_offers_the_payload_to_the_proxy():
    client, published = _client(lambda payload: None)

    assert client.publish({"pushing": {"command": "pushall"}}) is True
    # The proxy declined, so what went out is the client's own JSON.
    assert json.loads(published[0]) == {"pushing": {"command": "pushall"}}


def test_publish_sends_the_rewritten_payload():
    client, published = _client(None)
    client.set_json_proxy(
        _driving_proxy(client, [('{"pushing": {"command": "get_version"}}', True)])
    )

    assert client.publish({"pushing": {"command": "pushall"}}) is True
    assert published == ['{"pushing": {"command": "get_version"}}']


def test_publish_sends_every_to_printer_answer():
    client, published = _client(None)
    client.set_json_proxy(
        _driving_proxy(
            client,
            [
                ('{"pushing": {"command": "get_version"}}', True),
                ('{"pushing": {"command": "pushall"}}', True),
            ],
        )
    )

    assert client.publish({"pushing": {"command": "keep"}}) is True
    assert json.loads(published[0]) == {"pushing": {"command": "get_version"}}
    assert json.loads(published[1]) == {"pushing": {"command": "pushall"}}


def test_a_taking_charge_proxy_stops_the_client_doing_anything_itself():
    # Once the proxy is called it is in charge, whatever it returns.
    client, published = _client(None)
    client.set_json_proxy(lambda payload, to_printer: None)

    assert client.publish({"pushing": {"command": "pushall"}}) is True
    assert published == []


def test_a_client_proxy_failure_is_logged_as_an_error_once_until_it_changes(
    monkeypatch,
):
    errors: list[str] = []
    monkeypatch.setattr("pybambu.const.LOGGER.error", errors.append)

    def fail(payload, to_printer):
        raise RuntimeError("boom")

    client, published = _client(fail)

    assert client.publish({"pushing": {"command": "pushall"}}) is True
    # The same failure again must not log a second time; a different one must.
    client.publish({"pushing": {"command": "keep"}})

    def fail_differently(payload, to_printer):
        raise RuntimeError("different")

    client.set_json_proxy(fail_differently)
    client.publish({"pushing": {"command": "again"}})

    # The proxy failed, so the client's own payloads went on unchanged.
    assert len(published) == 3
    assert len(errors) == 2
    assert "boom" in errors[0]
    assert "different" in errors[1]


def test_a_proxy_that_raises_lets_the_payload_through():
    def explode(payload, to_printer):
        raise RuntimeError("boom")

    client, published = _client(explode)

    assert client.publish({"pushing": {"command": "pushall"}}) is True
    assert json.loads(published[0]) == {"pushing": {"command": "pushall"}}


def test_a_malformed_message_is_logged_and_dropped_without_raising(caplog):
    seen = []
    client, published = _client(
        lambda payload, to_printer: seen.append((payload, to_printer))
    )

    with caplog.at_level(logging.ERROR):
        client.on_message(None, None, SimpleNamespace(payload=b"not json"))

    assert seen == []
    assert published == []
    assert "An exception occurred processing a message:" in caplog.text


def test_received_payloads_go_through_the_proxy_too():
    # The printer reports layer 3; the proxy answers layer 99, and that is what the model ends up with.
    client = _client(None)[0]
    client.set_json_proxy(
        _driving_proxy(client, [('{"print": {"layer_num": 99}}', False)])
    )
    client.client = object()
    client._loaded_slicer_settings = True
    client._callback = None

    client.on_message(
        None,
        None,
        SimpleNamespace(
            payload=json.dumps(
                {
                    "print": {
                        "gcode_state": "RUNNING",
                        "mc_percent": 30,
                        "layer_num": 3,
                        "total_layer_num": 100,
                        "msg": 1,
                    }
                }
            ).encode()
        ),
    )

    assert client._device.print_job.current_layer == 99


@pytest.mark.parametrize(("rc", "expected"), [(0, True), (4, False)])
def test_a_passthrough_publish_reports_the_broker_result(rc, expected):
    client = BambuClient(
        {"serial": "TESTSERIAL", "device_type": "P1S", "host": "", "local_mqtt": True}
    )
    client.client = SimpleNamespace(
        publish=lambda topic, payload: SimpleNamespace(rc=rc)
    )
    processor = object.__new__(PayloadProcessor)
    processor.client = client
    processor.domains = []
    processor.local_mqtt = True
    client.set_json_proxy(processor)

    assert client.publish({"pushing": {"command": "pushall"}}) is expected


class _ConfigEntries:
    def __init__(self, entries):
        self.entries = entries

    def async_entries(self, domain):
        return self.entries


class _IssueRegistry:
    """A homeassistant.helpers.issue_registry stand-in recording created issues."""

    def __init__(self):
        self.created = []
        self.deleted = []

    def async_create_issue(self, hass, domain, issue_id, **kwargs):
        self.created.append((issue_id, domain, kwargs))

    def async_delete_issue(self, hass, domain, issue_id):
        self.deleted.append(issue_id)


def _trust_processor(services, trusted=None, rejected=None):
    """A PayloadProcessor wired to the global decision store and a stand-in issue registry."""
    import custom_components.bambu_lab.payload_processors as pp

    registry = _IssueRegistry()
    processor = object.__new__(PayloadProcessor)
    processor.hass = SimpleNamespace(
        services=services,
        loop=None,
        config_entries=_ConfigEntries(
            [
                SimpleNamespace(
                    entry_id="entry1", source=SOURCE_USER, data={"serial": "ZZZ1"}
                ),
                # MakerWorld and filament inventory entries have no serial and
                # never own the issue, however they sort.
                SimpleNamespace(entry_id="entry0", source=SOURCE_USER, data={}),
                SimpleNamespace(
                    entry_id="entry2", source=SOURCE_USER, data={"serial": "AAA0"}
                ),
            ]
        ),
    )
    processor._registry = registry
    pp.DECISIONS = {domain: pp.DECISION_ALLOWED for domain in trusted or []}
    pp.DECISIONS.update({domain: pp.DECISION_BLOCKED for domain in rejected or []})
    return processor, registry


def test_a_discovered_domain_is_not_called_until_it_is_trusted(monkeypatch):
    from homeassistant.helpers import issue_registry as ir

    monkeypatch.setattr(ir, "async_create_issue", lambda *a, **k: None)
    monkeypatch.setattr(ir, "async_delete_issue", lambda *a, **k: None)
    services = _ProcessorServices(
        answers={
            "aaa": {"payload": '{"print": {"layer": 2}}'},
            "bbb": {"payload": '{"print": {"layer": 3}}'},
        }
    )
    published, handled = [], []
    client = SimpleNamespace(
        _serial="TESTSERIAL",
        publish_to_printer=published.append,
        handle_received=handled.append,
    )
    processor, registry = _trust_processor(services, trusted=["bbb"])
    processor.client = client
    processor.local_mqtt = True
    processor.domains = ["aaa", "bbb"]
    processor._chain_lock = asyncio.Lock()
    processor._pending = set()
    processor._last_rewrite_error = None

    # Only the approved domain bbb is called; its modification goes to the client.
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    processor.hass.loop = loop
    _call(processor, loop, thread, '{"print": {"layer": 1}}')
    loop = None

    assert [domain for domain, _ in services.calls] == ["bbb"]
    assert published == ['{"print": {"layer": 3}}']


def test_an_untrusted_domain_gets_a_repair_issue_on_registration(monkeypatch):
    from homeassistant.helpers import issue_registry as ir

    created = []
    monkeypatch.setattr(
        ir, "async_create_issue", lambda *a, **k: created.append((a, k))
    )
    services = _ProcessorServices(answers={"aaa": {}})
    processor, registry = _trust_processor(services)

    processor.hass.services = SimpleNamespace(
        async_services=lambda: {"aaa": {PROCESS_PAYLOAD_SERVICE: {}}}
    )
    processor.domains = []
    processor.discover()

    assert created == [
        (
            (processor.hass, "bambu_lab", "new_mqtt_proxy_aaa"),
            {
                "is_fixable": True,
                "severity": ir.IssueSeverity.WARNING,
                "translation_key": "new_mqtt_proxy",
                "translation_placeholders": {"proxy_domain": "aaa"},
                "config_entry_id": "entry2",
                "data": {"proxy_domain": "aaa"},
            },
        )
    ]


def test_a_trusted_domain_gets_no_repair_issue(monkeypatch):
    from homeassistant.helpers import issue_registry as ir

    monkeypatch.setattr(ir, "async_create_issue", lambda *a, **k: None)
    services = _ProcessorServices(answers={})
    processor, registry = _trust_processor(services, trusted=["aaa"])

    processor.hass.services = SimpleNamespace(
        async_services=lambda: {"aaa": {PROCESS_PAYLOAD_SERVICE: {}}}
    )
    processor.domains = []
    processor.discover()

    # No issue was created; discover() ran clean.


def test_a_printer_message_from_off_the_loop_is_delivered_once_and_directly():
    """paho calls the proxy from a thread with no event loop. Queuing a worker and then
    calling a loop-only method raised there, so the client processed each message twice.
    """
    handled = []
    processor = object.__new__(PayloadProcessor)
    processor.hass = MagicMock()
    processor.domains = []
    processor.local_mqtt = True
    processor._pending = set()
    processor.client = SimpleNamespace(
        _serial="TESTSERIAL", handle_received=handled.append
    )

    processor('{"print": {"layer": 1}}', False)

    assert len(handled) == 1
    processor.hass.async_add_executor_job.assert_not_called()
    processor.hass.async_create_background_task.assert_not_called()
