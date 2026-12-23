"""JSON payloads to and from a printer are offered to a rewrite proxy first.

The proxy is the optional `bambu_mqtt_proxy` integration's rewrite_json service. When it
takes charge of a payload it drives the client with the answers; when it declines (or is
not loaded at all) the printer's own payload goes on unchanged.
"""

import asyncio
import json
import threading
from concurrent.futures import Future
from types import SimpleNamespace

import pytest

pytest.importorskip("homeassistant")

from pybambu.bambu_client import BambuClient

from custom_components.bambu_lab.coordinator import BambuDataUpdateCoordinator


class _ProxyServices:
    """A hass.services stand-in that answers from the event loop it is driven on."""

    def __init__(self, result=None, error=None):
        self.result = result
        self.error = error
        self.calls = []

    def has_service(self, domain, service):
        return True

    async def async_call(
        self, domain, service, data, blocking=False, return_response=False
    ):
        self.calls.append(data)
        if self.error is not None:
            raise self.error
        return self.result


def _make_coordinator(services, client=None):
    """A coordinator driven off a worker thread, the way the client calls it."""
    loop = asyncio.new_event_loop()
    loop_thread = threading.Thread(target=loop.run_forever, daemon=True)
    loop_thread.start()
    coordinator = object.__new__(BambuDataUpdateCoordinator)
    coordinator.hass = SimpleNamespace(services=services, loop=loop, data={})
    coordinator._last_rewrite_error = None
    if client is not None:
        coordinator.client = client
    return coordinator, loop, loop_thread


def _settle(outcome, coordinator, payload, is_to_printer=True):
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


def _rewrite_payload(services, payload='{"print": {"layer": 1}}', is_to_printer=True):
    """Call _rewrite_payload with a stand-in services object.

    Returns (published, handled, services): what the coordinator sent to the client.
    """
    published, handled = [], []
    client = SimpleNamespace(
        _serial="TESTSERIAL",
        publish_to_printer=published.append,
        handle_received=handled.append,
    )
    coordinator, loop, loop_thread = _make_coordinator(services, client=client)
    _call(coordinator, loop, loop_thread, payload, is_to_printer)
    return published, handled, services


def _failing_coordinator(error):
    """A coordinator whose service call fails on the event loop, to drive _rewrite_payload."""
    loop = asyncio.new_event_loop()
    loop_thread = threading.Thread(target=loop.run_forever, daemon=True)
    loop_thread.start()

    def explode(*args, **kwargs):
        raise error

    coordinator = object.__new__(BambuDataUpdateCoordinator)
    coordinator.hass = SimpleNamespace(
        services=SimpleNamespace(
            has_service=lambda domain, service: True, async_call=explode
        ),
        loop=loop,
        data={},
    )
    coordinator._last_rewrite_error = None
    coordinator.client = SimpleNamespace(
        publish_to_printer=lambda payload: None,
        handle_received=lambda message: None,
    )
    return coordinator, loop, loop_thread


def test_an_outgoing_payload_is_marked_as_such_to_the_proxy():
    services = _ProxyServices()

    _rewrite_payload(services, is_to_printer=True)
    _rewrite_payload(services, is_to_printer=False)

    assert services.calls == [
        {"payload": '{"print": {"layer": 1}}', "is_to_printer": True},
        {"payload": '{"print": {"layer": 1}}', "is_to_printer": False},
    ]


def test_no_proxy_service_sends_the_original_to_the_client():
    services = SimpleNamespace(
        has_service=lambda domain, service: False, async_call=None
    )

    published, handled, _ = _rewrite_payload(services)

    assert published == ['{"print": {"layer": 1}}']
    assert handled == []


def test_proxy_answers_drive_the_client_directly():
    services = _ProxyServices(
        result={
            "payloads": [{"payload": '{"print": {"layer": 2}}', "is_to_printer": True}]
        }
    )

    published, handled, _ = _rewrite_payload(services)

    assert published == ['{"print": {"layer": 2}}']
    assert handled == []
    assert services.calls == [
        {"payload": '{"print": {"layer": 1}}', "is_to_printer": True}
    ]


def test_a_from_printer_answer_is_fed_straight_back_into_the_client():
    services = _ProxyServices(
        result={
            "payloads": [{"payload": '{"print": {"layer": 5}}', "is_to_printer": False}]
        }
    )

    published, handled, _ = _rewrite_payload(services, is_to_printer=False)

    assert published == []
    assert len(handled) == 1
    assert json.loads(handled[0].payload.decode()) == {"print": {"layer": 5}}
    assert handled[0].topic == "device/TESTSERIAL/report"


@pytest.mark.parametrize("result", [{"payloads": []}, {}, None])
def test_a_proxy_that_declines_sends_the_original_to_the_client(result):
    published, handled, _ = _rewrite_payload(_ProxyServices(result=result))

    assert published == ['{"print": {"layer": 1}}']
    assert handled == []


@pytest.mark.parametrize("result", [{"payloads": []}, {}, None])
def test_a_declining_proxy_sends_the_original_back_for_from_printer_payloads(result):
    published, handled, _ = _rewrite_payload(
        _ProxyServices(result=result), is_to_printer=False
    )

    assert published == []
    assert len(handled) == 1
    assert handled[0].payload.decode() == '{"print": {"layer": 1}}'


def test_a_non_json_answer_falls_back_to_the_original():
    services = _ProxyServices(
        result={"payloads": [{"payload": "not json", "is_to_printer": True}]}
    )

    published, _, _ = _rewrite_payload(services)

    assert published == ['{"print": {"layer": 1}}']


def test_a_failing_proxy_sends_the_original_to_the_client():
    published, handled, _ = _rewrite_payload(_ProxyServices(error=RuntimeError("boom")))

    assert published == ['{"print": {"layer": 1}}']
    assert handled == []


def test_a_failing_proxy_is_logged_as_an_error_once_until_it_changes(monkeypatch):
    coordinator, loop, loop_thread = _failing_coordinator(RuntimeError("boom"))
    errors: list[str] = []
    monkeypatch.setattr(
        "custom_components.bambu_lab.coordinator.LOGGER.error", errors.append
    )

    _call(coordinator, loop, loop_thread, '{"a": 1}', stop=False)
    # The same failure again on another payload must not log a second time.
    _call(coordinator, loop, loop_thread, '{"b": 2}')

    # A failing proxy logs an error, but only once per distinct failure message.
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
    coordinator.hass.services.async_call = lambda *a, **k: (_ for _ in ()).throw(
        RuntimeError("different")
    )
    _call(coordinator, loop, loop_thread, '{"a": 1}', stop=False)
    coordinator.hass.services.async_call = lambda *a, **k: (_ for _ in ()).throw(
        RuntimeError("boom")
    )
    _call(coordinator, loop, loop_thread, '{"a": 1}')

    assert len(errors) == 3
    assert "boom" in errors[0]
    assert "different" in errors[1]
    assert "boom" in errors[2]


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


def test_a_from_printer_answer_is_handled_like_a_received_payload():
    # The proxy answers an outgoing request with a report from the printer's point of view.
    client, published = _client(None)
    client.set_json_proxy(
        _driving_proxy(
            client,
            [
                (
                    '{"print": {"gcode_state": "RUNNING", "mc_percent": 30, "layer_num": 7, "total_layer_num": 100, "msg": 1}}',
                    False,
                )
            ],
        )
    )
    client._loaded_slicer_settings = True
    client._callback = None

    assert client.publish({"pushing": {"command": "pushall"}}) is True
    # The to-printer original was replaced by an answer that goes nowhere near the printer.
    assert published == []
    assert client._device.print_job.current_layer == 7
