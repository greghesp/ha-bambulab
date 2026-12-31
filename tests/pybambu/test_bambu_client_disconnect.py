import asyncio
import errno
import socket
import ssl
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

import paho.mqtt.client as mqtt
from paho.mqtt.reasoncodes import PacketTypes
from pybambu.bambu_client import BambuClient, ChamberImageThread, MqttThread
from pybambu.const import LOGGER
from pybambu.mock_mqtt_client import MockMQTTClient


def _rc(code, packet_type=PacketTypes.DISCONNECT):
    """A paho 2.x reason code carrying the given numeric value. paho 2.x only
    names the MQTT 5 reason codes, and this printer speaks 3.1.1, so the raw
    value is set directly - comparisons against ints behave as before."""
    rc = mqtt.ReasonCode(packet_type, "Success")
    rc.value = code
    return rc


class TestAccessDeniedDisconnect(unittest.TestCase):
    """CONNACK code 5 means the printer rejected the access code - typically because a
    factory reset regenerated it. The client already stops retrying in that case; these
    pin the event that lets the integration layer react (refresh the code from Bambu
    Cloud, or raise a repair issue)."""

    def setUp(self):
        self.client = BambuClient(
            {
                "host": "192.0.2.10",
                "serial": "TESTSERIAL123",
                "enable_camera": False,
            }
        )
        self.events = []
        self.client._callback = self.events.append
        self.client.client = MagicMock()

    def test_access_denied_fires_the_event(self):
        self.client.on_disconnect(None, None, None, _rc(5))

        self.assertIn("event_printer_access_denied", self.events)

    def test_other_error_codes_do_not_fire_it(self):
        self.client.on_disconnect(None, None, None, _rc(16))

        self.assertNotIn("event_printer_access_denied", self.events)

    def test_a_repeated_access_denied_fires_the_event_once(self):
        self.client.on_disconnect(None, None, None, _rc(5))
        self.client.on_disconnect(None, None, None, _rc(5))

        self.assertEqual(self.events.count("event_printer_access_denied"), 1)


class TestRefusedConnection(unittest.TestCase):
    """paho calls on_connect with the CONNACK code the printer sent, then reports every refused
    connection to on_disconnect as code 5, whatever the reason. Only CONNACK 4 (bad user name or
    password) and 5 (not authorised) mean the access code was rejected."""

    def setUp(self):
        self.client = BambuClient(
            {
                "host": "192.0.2.10",
                "serial": "TESTSERIAL123",
                "enable_camera": False,
            }
        )
        self.events = []
        self.client._callback = self.events.append
        self.client.client = MagicMock()

    def _refuse(self, connack_code):
        self.client.on_connect(None, None, {}, _rc(connack_code))
        self.client.on_disconnect(None, None, None, _rc(5))

    def test_a_refused_connection_is_not_used(self):
        self.client.on_connect(None, None, {}, _rc(5))

        self.assertFalse(self.client.connected)
        self.client.client.subscribe.assert_not_called()
        self.client.client.publish.assert_not_called()

    def test_server_unavailable_is_retried(self):
        self._refuse(3)

        self.assertNotIn("event_printer_access_denied", self.events)
        self.client.client.disconnect.assert_not_called()

    def test_bad_user_name_or_password_is_access_denied(self):
        self._refuse(4)

        self.assertIn("event_printer_access_denied", self.events)
        self.client.client.disconnect.assert_called_once()

    def test_access_denied_after_server_unavailable_still_fires_the_event(self):
        self._refuse(3)
        self._refuse(5)

        self.assertEqual(self.events.count("event_printer_access_denied"), 1)
        self.client.client.disconnect.assert_called_once()


class TestMockPrinterConnection(unittest.TestCase):
    def test_p3c_mock_connection_sets_online_and_ready(self):
        client = BambuClient(
            {
                "host": "",
                "serial": "MOCK-P3C",
                "device_type": "P3C",
                "auth_token": "",
            }
        )
        events = []
        client._callback = events.append
        mock = MockMQTTClient("MOCK-P3C")
        client.client = mock
        mock.on_connect = client.on_connect
        mock.on_disconnect = client.on_disconnect
        mock.on_message = client.on_message

        mock.connect("mock-broker")

        self.assertTrue(client.connected)
        self.assertTrue(client.get_device().info.online)
        self.assertTrue(client.get_device().has_full_printer_data)
        self.assertIn("event_printer_ready", events)
        client.disconnect()


class _StubBroker:
    """A plain-TCP MQTT 3.1.1 broker that answers the Nth CONNECT with codes[N] (the last code
    repeats) and then acknowledges subscriptions and pings."""

    def __init__(self, codes):
        self.codes = list(codes)
        self.connacks = []
        self._server = socket.create_server(("127.0.0.1", 0))
        self.port = self._server.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def close(self):
        self._server.close()

    def _accept(self):
        while True:
            try:
                conn, _ = self._server.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    @staticmethod
    def _read_packet(conn):
        header = conn.recv(1)
        if not header:
            return None, b""
        length, multiplier = 0, 1
        while True:
            byte = conn.recv(1)[0]
            length += (byte & 0x7F) * multiplier
            multiplier *= 128
            if not byte & 0x80:
                break
        body = b""
        while len(body) < length:
            chunk = conn.recv(length - len(body))
            if not chunk:
                return None, b""
            body += chunk
        return header[0] >> 4, body

    def _serve(self, conn):
        with conn:
            try:
                packet_type, _ = self._read_packet(conn)
                if packet_type != 1:  # CONNECT
                    return
                code = self.codes[min(len(self.connacks), len(self.codes) - 1)]
                self.connacks.append(code)
                conn.sendall(bytes([0x20, 0x02, 0x00, code]))
                while code == 0:
                    packet_type, body = self._read_packet(conn)
                    if packet_type is None or packet_type == 14:  # closed / DISCONNECT
                        return
                    if packet_type == 8:  # SUBSCRIBE -> SUBACK
                        conn.sendall(bytes([0x90, 0x03]) + body[:2] + b"\x00")
                    elif packet_type == 12:  # PINGREQ -> PINGRESP
                        conn.sendall(b"\xd0\x00")
            except OSError:
                pass


class TestRefusedConnectionWithPaho(unittest.TestCase):
    """The same, end to end with the real paho client: a printer that turns the first connection
    away as "server unavailable" is connected on the next attempt."""

    def test_server_unavailable_then_accepted(self):
        broker = _StubBroker([3, 0])
        self.addCleanup(broker.close)
        client = BambuClient(
            {
                "host": "127.0.0.1",
                "serial": "TESTSERIAL123",
                "access_code": "12345678",
                "local_mqtt": True,
                "enable_camera": False,
                "file_cache_path": tempfile.mkdtemp(),
            }
        )
        client._port = broker.port
        events = []

        with (
            patch.object(BambuClient, "setup_tls"),
            patch.object(BambuClient, "probe_remote_media_sources"),
        ):
            asyncio.run(client.connect(callback=events.append))
        self.addCleanup(client.disconnect)

        deadline = time.monotonic() + 10
        while not client.connected and time.monotonic() < deadline:
            time.sleep(0.05)

        self.assertTrue(client.connected)
        self.assertEqual(broker.connacks, [3, 0])
        self.assertNotIn("event_printer_access_denied", events)


class _StuckThread(threading.Thread):
    """Stands in for a child thread that ignores stop(), e.g. blocked in a socket call."""

    def __init__(self):
        super().__init__(daemon=True)
        self._release = threading.Event()
        self.stop_called = False

    def stop(self):
        self.stop_called = True

    def run(self):
        self._release.wait(30)

    def release(self):
        self._release.set()


class TestDisconnectNeverBlocks(unittest.TestCase):
    """_on_disconnect runs on paho's network thread. If it blocks, paho's own reconnect
    never runs and the printer stays offline with nothing logged (#2129)."""

    def setUp(self):
        self.client = BambuClient(
            {
                "host": "192.0.2.10",
                "serial": "TESTSERIAL123",
                "enable_camera": False,
            }
        )
        self.client._callback = lambda event: None
        self.client.client = MagicMock()
        self.stuck = _StuckThread()
        self.stuck.start()
        self.addCleanup(self.stuck.release)

    def _assert_returns_promptly(self):
        start = time.monotonic()
        with patch("pybambu.bambu_client.THREAD_STOP_TIMEOUT", 0.05):
            self.client._on_disconnect()
        self.assertLess(time.monotonic() - start, 5)
        self.assertTrue(self.stuck.stop_called)

    def test_stuck_watchdog_does_not_block(self):
        self.client._watchdog = self.stuck
        self._assert_returns_promptly()

    def test_stuck_camera_does_not_block(self):
        self.client._camera = self.stuck
        self._assert_returns_promptly()
        self.assertIsNone(self.client._camera)

    def test_stuck_thread_is_logged(self):
        self.client._camera = self.stuck
        with self.assertLogs(LOGGER, level="WARNING") as logs:
            self._assert_returns_promptly()
        self.assertTrue(any("did not stop" in line for line in logs.output))


class TestChamberConnectTimeout(unittest.TestCase):
    def test_connect_has_a_timeout_and_a_timeout_only_logs_at_debug(self):
        client = MagicMock()
        client._access_code = "12345678"
        client._device.info.ip_address = "192.0.2.10"
        client._device.info.device_type = "P1S"
        thread = ChamberImageThread(client)
        timeouts = []

        def connect(address, timeout=None):
            timeouts.append(timeout)
            thread.stop()
            raise TimeoutError("timed out")

        with (
            patch("pybambu.bambu_client.socket.create_connection", side_effect=connect),
            self.assertNoLogs(LOGGER, level="ERROR"),
        ):
            thread.run()

        self.assertEqual(len(timeouts), 1)
        self.assertIsNotNone(timeouts[0])


class _MqttThreadRetryTestCase(unittest.TestCase):
    """Runs MqttThread.run against scripted connect results and records each retry delay."""

    def setUp(self):
        self.client = MagicMock()
        self.client._local_mqtt = True
        self.client.host = "printer.lan"
        self.client._device.info.device_type = "P1S"
        self.thread = MqttThread(self.client)
        self.delays = []

    def _run(self, connect_results):
        results = iter(connect_results)

        def connect(*args, **kwargs):
            result = next(results)
            if isinstance(result, Exception):
                raise result

        def wait(timeout=None):
            self.delays.append(timeout)
            return len(self.delays) >= 20

        self.client.client.connect.side_effect = connect
        # A successful connect drops straight back into the retry loop.
        self.client.client.loop_forever.side_effect = ConnectionError("lost")
        with patch.object(self.thread._stop_event, "wait", side_effect=wait):
            self.thread.run()


class TestMqttDnsFailureBackoff(_MqttThreadRetryTestCase):
    """A printer added by hostname whose DNS entry disappears while it is off must not
    retry every second and fill the log with errors."""

    def test_retry_delay_grows_and_is_capped(self):
        dns_error = socket.gaierror(-2, "Name or service not known")
        with self.assertLogs(LOGGER, level="DEBUG") as logs:
            self._run([dns_error] * 20)

        self.assertEqual(self.delays[:6], [5, 10, 20, 40, 60, 60])
        self.assertEqual(max(self.delays), 60)
        warnings = [line for line in logs.output if line.startswith("WARNING")]
        self.assertEqual(len(warnings), 1)
        self.assertFalse([line for line in logs.output if line.startswith("ERROR")])

    def test_retry_delay_resets_after_a_successful_connect(self):
        dns_error = socket.gaierror(-2, "Name or service not known")
        with self.assertLogs(LOGGER, level="DEBUG") as logs:
            # The successful connect is followed by a ConnectionError, which waits 5 seconds.
            self._run([dns_error, dns_error, dns_error, None] + [dns_error] * 16)

        self.assertEqual(self.delays[:6], [5, 10, 20, 5, 5, 10])
        warnings = [line for line in logs.output if line.startswith("WARNING")]
        self.assertEqual(len(warnings), 2)


class TestMqttCertificateFailure(_MqttThreadRetryTestCase):
    """A printer whose TLS certificate fails verification fails every attempt the same way until the
    integration is updated, so the listener must log it once and stop instead of retrying every
    second with two errors logged each time."""

    @staticmethod
    def _cert_error():
        return ssl.SSLCertVerificationError(
            1,
            "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: "
            "unable to get local issuer certificate (_ssl.c:1032)",
        )

    def _errors(self, logs):
        return [line for line in logs.output if line.startswith("ERROR")]

    def test_logs_one_error_and_stops(self):
        with self.assertLogs(LOGGER, level="DEBUG") as logs:
            self._run([self._cert_error() for _ in range(20)])

        self.assertEqual(self.client.client.connect.call_count, 1)
        self.assertEqual(self.delays, [])
        errors = self._errors(logs)
        self.assertEqual(len(errors), 1)
        self.assertIn("certificate", errors[0])
        self.assertIn("Not retrying", errors[0])

    def test_stops_once_a_printer_that_was_off_fails_verification(self):
        with self.assertLogs(LOGGER, level="DEBUG") as logs:
            self._run(
                [
                    TimeoutError("timed out"),
                    TimeoutError("timed out"),
                    self._cert_error(),
                ]
                + [self._cert_error() for _ in range(17)]
            )

        self.assertEqual(self.client.client.connect.call_count, 3)
        self.assertEqual(self.delays, [5, 5])
        self.assertEqual(len(self._errors(logs)), 1)


class TestMqttUnreachableError(_MqttThreadRetryTestCase):
    """A powered-off printer on the LAN commonly raises EHOSTUNREACH; that is expected
    and must not spam ERROR logs while retrying."""

    def test_unreachable_host_logs_at_debug_once_without_error(self):
        err = OSError(errno.EHOSTUNREACH, "Host is unreachable")
        with self.assertLogs(LOGGER, level="DEBUG") as logs:
            self._run([err] * 20)

        self.assertEqual(self.delays[:3], [5, 5, 5])
        self.assertFalse(
            [line for line in logs.output if line.startswith(("ERROR", "WARNING"))]
        )
        debug_lines = [
            line
            for line in logs.output
            if line.startswith("DEBUG") and "Could not connect to printer" in line
        ]
        self.assertEqual(len(debug_lines), 1)

    def test_unexpected_oserror_still_logs_at_error_once(self):
        err = OSError(errno.EACCES, "Permission denied")
        with self.assertLogs(LOGGER, level="DEBUG") as logs:
            self._run([err] * 20)

        errors = [line for line in logs.output if line.startswith("ERROR")]
        self.assertEqual(len(errors), 2)
        self.assertIn("Permission denied", errors[1])
