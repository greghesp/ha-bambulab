"""JSON payloads to and from a printer are offered to payload processors first.

Payload processors are any integration's bambu_lab_process_mqtt_payload service. They are
called serially, each only ever seeing the original payload or the modified version the
previous processors returned; their "added" answers never travel down the chain. An
"added" answer is delivered in whichever direction it names, which need not be the one
its payload was travelling. When no processor answers (none registered, unhappy, slow,
or declining) the printer's own payload goes on unchanged.
"""

import asyncio
import json
import threading
from concurrent.futures import Future
from types import SimpleNamespace

import pytest

pytest.importorskip("homeassistant")

from pybambu.bambu_client import BambuClient

from custom_components.bambu_lab.const import PROCESS_PAYLOAD_SERVICE
from custom_components.bambu_lab.coordinator import BambuDataUpdateCoordinator


class _ProcessorServices:
    """A hass.services stand-in, answered from the event loop it is driven on.

    answers maps a domain to the response its processor returns; errors maps a domain
    to an error the service call returns as its result (how a failing service surfaces
    to a blocking caller).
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
            return self.errors[domain]
        return self.answers.get(domain)


def _make_coordinator(services, client=None, domains=None):
    """A coordinator driven off a worker thread, the way the client calls it."""
    loop = asyncio.new_event_loop()
    loop_thread = threading.Thread(target=loop.run_forever, daemon=True)
    loop_thread.start()
    coordinator = object.__new__(BambuDataUpdateCoordinator)
    coordinator.hass = SimpleNamespace(services=services, loop=loop, data={})
    coordinator._last_rewrite_error = None
    coordinator._payload_processor_domains = (
        list(domains) if domains is not None else sorted(services.answers)
    )
    if client is not None:
        coordinator.client = client
    return coordinator, loop, loop_thread


def _settle(outcome, coordinator, payload, is_to_printer):
    """Runs off the event loop, so the call the coordinator makes onto it can complete."""
    try:
        outcome.set_result(coordinator._rewrite_payload(payload, is_to_printer))
    except Exception as err:  # noqa: BLE001
        outcome.set_exception(err)


def _call(coordinator, loop, loop_thread, payload, is_to_printer=True, stop=True):
    """Call _rewrite_payload from a worker thread and wait for its answer."""
    outcome: Future = Future()
    worker = threading.Thread(
        target=lambda: _settle(outcome, coordinator, payload, is_to_printer)
    )
    worker.start()
    worker.join(timeout=15)
    if stop:
        loop.call_soon_threadsafe(loop.stop)
        loop_thread.join(timeout=5)
        loop.close()
    assert outcome.done(), "_rewrite_payload did not answer"
    return outcome.result()


def _run(services, domains=None, payload='{"print": {"layer": 1}}', is_to_printer=True):
    """Call _rewrite_payload with a stand-in services object.

    Returns (published, handled, services): what the coordinator sent to the client.
    """
    published, handled = [], []
    client = SimpleNamespace(
        _serial="TESTSERIAL",
        publish_to_printer=published.append,
        handle_received=handled.append,
    )
    coordinator, loop, loop_thread = _make_coordinator(
        services, client=client, domains=domains
    )
    _call(coordinator, loop, loop_thread, payload, is_to_printer)
    return published, handled, services


def _failing_coordinator(error, domains=("aaa",)):
    """A coordinator whose service call fails on the event loop, to drive _rewrite_payload.

    The failure is returned as a result, the way a service call failure surfaces to a
    blocking caller; a call that raises directly would escape the coordinator's chain.
    """
    loop = asyncio.new_event_loop()
    loop_thread = threading.Thread(target=loop.run_forever, daemon=True)
    loop_thread.start()

    async def fail(*args, **kwargs):
        return error

    coordinator = object.__new__(BambuDataUpdateCoordinator)
    coordinator.hass = SimpleNamespace(
        services=SimpleNamespace(async_call=fail), loop=loop
    )
    coordinator._last_rewrite_error = None
    coordinator._payload_processor_domains = list(domains)
    coordinator.client = SimpleNamespace(
        _serial="TESTSERIAL",
        publish_to_printer=lambda payload: None,
        handle_received=lambda message: None,
    )
    return coordinator, loop, loop_thread


def test_an_outgoing_payload_is_marked_as_such_to_the_processors():
    services = _ProcessorServices(answers={"aaa": {"payloads": []}})

    _run(services, is_to_printer=True)
    _run(services, is_to_printer=False)

    assert services.calls == [
        (
            "aaa",
            {
                "payload": '{"print": {"layer": 1}}',
                "is_to_printer": True,
                "serial": "TESTSERIAL",
            },
        ),
        (
            "aaa",
            {
                "payload": '{"print": {"layer": 1}}',
                "is_to_printer": False,
                "serial": "TESTSERIAL",
            },
        ),
    ]


def test_no_processor_service_sends_the_original_to_the_client():
    services = _ProcessorServices(services={})

    published, handled, _ = _run(services)

    assert published == ['{"print": {"layer": 1}}']
    assert handled == []


def test_a_modified_answer_is_what_goes_to_the_client():
    services = _ProcessorServices(
        answers={
            "aaa": {
                "payloads": [{"kind": "modified", "payload": '{"print": {"layer": 2}}'}]
            }
        }
    )

    published, handled, _ = _run(services)

    assert published == ['{"print": {"layer": 2}}']
    assert handled == []


def test_a_from_printer_answer_is_fed_straight_back_into_the_client():
    services = _ProcessorServices(
        answers={
            "aaa": {
                "payloads": [{"kind": "modified", "payload": '{"print": {"layer": 5}}'}]
            }
        }
    )

    published, handled, _ = _run(services, is_to_printer=False)

    assert published == []
    assert len(handled) == 1
    assert json.loads(handled[0].payload.decode()) == {"print": {"layer": 5}}
    assert handled[0].topic == "device/TESTSERIAL/report"


@pytest.mark.parametrize("result", [{"payloads": []}, {}, None])
def test_a_processor_that_declines_sends_the_original_to_the_client(result):
    published, handled, _ = _run(_ProcessorServices(answers={"aaa": result}))

    assert published == ['{"print": {"layer": 1}}']
    assert handled == []


@pytest.mark.parametrize("result", [{"payloads": []}, {}, None])
def test_a_declining_processor_sends_the_original_back_for_from_printer_payloads(
    result,
):
    published, handled, _ = _run(
        _ProcessorServices(answers={"aaa": result}), is_to_printer=False
    )

    assert published == []
    assert len(handled) == 1
    assert handled[0].payload.decode() == '{"print": {"layer": 1}}'


def test_a_non_json_answer_falls_back_to_the_original():
    services = _ProcessorServices(
        answers={"aaa": {"payloads": [{"kind": "modified", "payload": "not json"}]}}
    )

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
        return RuntimeError("different")

    coordinator.hass.services.async_call = fail_differently
    _call(coordinator, loop, loop_thread, '{"a": 1}', stop=False)

    async def fail_again(*args, **kwargs):
        return RuntimeError("boom")

    coordinator.hass.services.async_call = fail_again
    _call(coordinator, loop, loop_thread, '{"a": 1}')

    assert len(errors) == 3
    assert "boom" in errors[0]
    assert "different" in errors[1]
    assert "boom" in errors[2]


def test_processors_are_called_in_domain_order_chaining_the_modifications():
    services = _ProcessorServices(
        answers={
            "bbb": {
                "payloads": [{"kind": "modified", "payload": '{"print": {"layer": 3}}'}]
            },
            "aaa": {
                "payloads": [{"kind": "modified", "payload": '{"print": {"layer": 2}}'}]
            },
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
            "aaa": {
                "payloads": [{"kind": "modified", "payload": '{"print": {"layer": 2}}'}]
            },
            "bbb": {"payloads": []},
        }
    )

    published, _, services2 = _run(services)

    assert services2.calls[1][1]["payload"] == '{"print": {"layer": 2}}'
    assert published == ['{"print": {"layer": 2}}']


def test_an_unchanged_payload_is_offered_to_the_next_processors():
    services = _ProcessorServices(
        answers={
            "aaa": {
                "payloads": [
                    {"kind": "unchanged"},
                    {
                        "kind": "added",
                        "to_printer": True,
                        "payload": '{"info": {"seen": 1}}',
                    },
                ]
            },
            "bbb": {
                "payloads": [
                    {"kind": "modified", "payload": '{"print": {"layer": 43}}'}
                ]
            },
        }
    )

    published, _, _ = _run(services)

    # The unchanged answer leaves the payload as aaa saw it; bbb modifies it.
    assert services.calls[1][1]["payload"] == '{"print": {"layer": 1}}'
    assert sorted(published) == sorted(
        ['{"print": {"layer": 43}}', '{"info": {"seen": 1}}']
    )


def test_an_added_payload_is_delivered_and_not_passed_to_other_processors():
    services = _ProcessorServices(
        answers={
            "aaa": {
                "payloads": [
                    {"kind": "modified", "payload": '{"print": {"layer": 2}}'},
                    {
                        "kind": "added",
                        "to_printer": True,
                        "payload": '{"info": {"added": 1}}',
                    },
                ]
            },
            "bbb": {"payloads": []},
        }
    )

    published, _, _ = _run(services)

    # bbb only saw the modified payload, never the added one.
    assert services.calls[1][1]["payload"] == '{"print": {"layer": 2}}'
    assert sorted(published) == sorted(
        ['{"print": {"layer": 2}}', '{"info": {"added": 1}}']
    )


def test_an_added_payload_can_go_the_other_way_from_the_payload_it_was_offered():
    services = _ProcessorServices(
        answers={
            "aaa": {
                "payloads": [
                    {
                        "kind": "added",
                        "to_printer": True,
                        "payload": '{"print": {"command": "start"}}',
                    },
                ]
            },
        }
    )

    published, handled, services2 = _run(services, is_to_printer=False)

    # A report from the printer could produce a command for the printer.
    assert services2.calls[0][1]["is_to_printer"] is False
    assert published == ['{"print": {"command": "start"}}']
    # The report itself still goes on, unmodified.
    assert len(handled) == 1


def test_an_added_answer_without_a_direction_is_dropped(monkeypatch):
    services = _ProcessorServices(
        answers={
            "aaa": {
                "payloads": [
                    {"kind": "added", "payload": '{"info": {"added": 1}}'},
                    {"kind": "modified", "payload": '{"print": {"layer": 2}}'},
                ]
            },
        }
    )
    errors: list[str] = []
    monkeypatch.setattr(
        "custom_components.bambu_lab.coordinator.LOGGER.error",
        lambda message, *args: errors.append(message % args if args else message),
    )

    published, handled, _ = _run(services)

    assert published == ['{"print": {"layer": 2}}']
    assert handled == []
    assert any("to_printer" in error for error in errors)


def test_an_unknown_kind_is_dropped_and_the_other_answers_still_apply(monkeypatch):
    services = _ProcessorServices(
        answers={
            "aaa": {
                "payloads": [
                    {"kind": "unknown", "payload": '{"info": {"extra": 1}}'},
                    {"kind": "modified", "payload": '{"print": {"layer": 2}}'},
                ]
            },
            "bbb": {"payloads": []},
        }
    )
    errors: list[str] = []
    monkeypatch.setattr(
        "custom_components.bambu_lab.coordinator.LOGGER.error",
        lambda message, *args: errors.append(message % args if args else message),
    )

    published, _, _ = _run(services)

    assert services.calls[1][1]["payload"] == '{"print": {"layer": 2}}'
    assert published == ['{"print": {"layer": 2}}']
    assert any("unknown" in error for error in errors)


def test_a_failing_later_processor_sends_what_it_was_offered_and_stops_the_chain():
    services = _ProcessorServices(
        answers={
            "aaa": {
                "payloads": [{"kind": "modified", "payload": '{"print": {"layer": 2}}'}]
            },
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

    Each answer is (payload, is_to_printer). Returns True once it has fed them all in.
    """

    def proxy(payload, is_to_printer):
        for answer_payload, answer_is_to_printer in answers:
            if answer_is_to_printer:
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
    client.set_json_proxy(lambda payload, is_to_printer: None)

    assert client.publish({"pushing": {"command": "pushall"}}) is True
    assert published == []


def test_a_client_proxy_failure_is_logged_as_an_error_once_until_it_changes(
    monkeypatch,
):
    errors: list[str] = []
    monkeypatch.setattr("pybambu.const.LOGGER.error", errors.append)

    def fail(payload, is_to_printer):
        raise RuntimeError("boom")

    client, published = _client(fail)

    assert client.publish({"pushing": {"command": "pushall"}}) is True
    # The same failure again must not log a second time; a different one must.
    client.publish({"pushing": {"command": "keep"}})

    def fail_differently(payload, is_to_printer):
        raise RuntimeError("different")

    client.set_json_proxy(fail_differently)
    client.publish({"pushing": {"command": "again"}})

    # The proxy failed, so the client's own payloads went on unchanged.
    assert len(published) == 3
    assert len(errors) == 2
    assert "boom" in errors[0]
    assert "different" in errors[1]


def test_a_proxy_that_raises_lets_the_payload_through():
    def explode(payload, is_to_printer):
        raise RuntimeError("boom")

    client, published = _client(explode)

    assert client.publish({"pushing": {"command": "pushall"}}) is True
    assert json.loads(published[0]) == {"pushing": {"command": "pushall"}}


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
