"""A printer that answers port 990 in cleartext must say what it answered (#2417)."""

import logging
import socket
import ssl
import threading
import unittest
from unittest.mock import MagicMock, patch

from pybambu import bambu_client
from pybambu.bambu_client import BambuClient, read_cleartext_reply

LOGGER_NAME = "pybambu"
REFUSAL = b"421 There are too many connections from your internet address.\r\n"


class _BannerServer:
    """Accepts connections on localhost and sends each one the same bytes, like vsFTPd refusing a session."""

    def __init__(self, banner: bytes):
        self._banner = banner
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(8)
        self._sock.settimeout(0.2)
        self.port = self._sock.getsockname()[1]
        self.connections = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        while not self._stop.is_set():
            try:
                conn, _addr = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            self.connections += 1
            with conn:
                if self._banner:
                    conn.sendall(self._banner)
                try:
                    conn.settimeout(0.5)
                    conn.recv(1024)
                except OSError:
                    pass

    def close(self):
        self._stop.set()
        self._sock.close()
        self._thread.join(timeout=2)


def _client():
    client = BambuClient(
        {
            "serial": "TESTSERIAL",
            "device_type": "H2D",
            "host": "127.0.0.1",
            "local_mqtt": True,
            "access_code": "12345678",
        }
    )
    client._device = MagicMock()
    client._device.info.ip_address = "127.0.0.1"
    return client


class TestReadCleartextReply(unittest.TestCase):
    def test_returns_the_first_line_the_server_sends(self):
        server = _BannerServer(REFUSAL)
        self.addCleanup(server.close)

        reply = read_cleartext_reply("127.0.0.1", server.port, timeout=2.0)

        self.assertEqual(
            reply, "421 There are too many connections from your internet address."
        )

    def test_returns_none_when_the_server_sends_nothing(self):
        server = _BannerServer(b"")
        self.addCleanup(server.close)

        self.assertIsNone(read_cleartext_reply("127.0.0.1", server.port, timeout=0.3))

    def test_returns_none_for_binary_data(self):
        server = _BannerServer(b"\x15\x03\x03\x00\x02\x02\x46")
        self.addCleanup(server.close)

        self.assertIsNone(read_cleartext_reply("127.0.0.1", server.port, timeout=2.0))

    def test_returns_none_when_nothing_listens(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]

        self.assertIsNone(read_cleartext_reply("127.0.0.1", port, timeout=1.0))


class TestFtpConnectionCleartextRefusal(unittest.TestCase):
    def setUp(self):
        self.server = _BannerServer(REFUSAL)
        self.addCleanup(self.server.close)
        patcher = patch.object(bambu_client, "FTPS_PORT", self.server.port)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = _client()

    def test_warns_with_the_printers_reply_and_still_raises(self):
        with self.assertLogs(LOGGER_NAME, level="DEBUG") as logs:
            with self.assertRaises(ssl.SSLError) as raised:
                self.client.ftp_connection()

        self.assertEqual(raised.exception.reason, "WRONG_VERSION_NUMBER")
        warnings = [
            r.getMessage() for r in logs.records if r.levelno >= logging.WARNING
        ]
        self.assertEqual(len(warnings), 1)
        self.assertIn("421 There are too many connections", warnings[0])

    def test_same_reply_is_only_warned_once(self):
        with self.assertLogs(LOGGER_NAME, level="DEBUG") as logs:
            for _ in range(3):
                with self.assertRaises(ssl.SSLError):
                    self.client.ftp_connection()

        warnings = [r for r in logs.records if r.levelno >= logging.WARNING]
        self.assertEqual(len(warnings), 1)


if __name__ == "__main__":
    unittest.main()
