"""The connection test's MQTT listener must drop payloads it cannot process."""

import asyncio
import logging
from types import SimpleNamespace

import pytest
from pybambu import bambu_client as bambu_client_module
from pybambu.bambu_client import BambuClient


class _StopAfterMessage(Exception):
    """Raised after the fake listener delivered one message, to end the test."""


class _FakeMqttClient:
    def __init__(self, payload):
        self.payload = payload
        self.on_connect = None
        self.on_message = None
        self.on_disconnect = None

    def username_pw_set(self, *args, **kwargs):
        pass

    def connect(self, host, port):
        pass

    def loop_start(self):
        self.on_message(None, None, SimpleNamespace(payload=self.payload))
        raise _StopAfterMessage()

    def loop_stop(self):
        pass

    def disconnect(self):
        pass


def _run_connection_test(monkeypatch, payload):
    client = BambuClient(
        {"host": "127.0.0.1", "local_mqtt": True, "serial": "TESTSERIAL123"}
    )
    client.setup_tls = lambda: None
    fake = _FakeMqttClient(payload)
    monkeypatch.setattr(bambu_client_module.mqtt, "Client", lambda *a, **k: fake)
    asyncio.run(client.try_connection())


@pytest.mark.parametrize(
    "payload",
    [b"not json", b"[]", b"null", b"123", b'"text"'],
    ids=["malformed", "array", "null", "number", "string"],
)
def test_connection_test_drops_unusable_payloads(monkeypatch, caplog, payload):
    with caplog.at_level(logging.ERROR), pytest.raises(_StopAfterMessage):
        _run_connection_test(monkeypatch, payload)

    assert "An exception occurred processing a message:" in caplog.text


@pytest.mark.parametrize(
    "payload",
    [
        b'{"print": null}',
        b'{"print": []}',
        b'{"print": "not-an-object"}',
        b'{"info": []}',
    ],
    ids=["print-null", "print-list", "print-string", "info-list"],
)
def test_connection_test_drops_non_object_sections(monkeypatch, payload):
    with pytest.raises(_StopAfterMessage):
        _run_connection_test(monkeypatch, payload)


def test_connection_test_keeps_processing_valid_objects(monkeypatch, caplog):
    with caplog.at_level(logging.ERROR), pytest.raises(_StopAfterMessage):
        _run_connection_test(monkeypatch, b'{"info": {"command": "get_version"}}')

    assert "An exception occurred processing a message:" not in caplog.text
