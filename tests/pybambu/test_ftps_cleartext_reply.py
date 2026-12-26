"""A printer that answers port 990 in cleartext must say what it answered (#2417)."""

import logging
import socket
import ssl
import threading
import unittest
from unittest.mock import MagicMock, patch

from pybambu import bambu_client
from pybambu.bambu_client import BambuClient, read_cleartext_reply
from pybambu.media_sources import RemoteMediaFile
from pybambu.model_cache import ModelCache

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


class TestUnmatchedModelCandidatesLogged(unittest.TestCase):
    def setUp(self):
        self.print_job = MagicMock()
        self.print_job.gcode_file = ""
        self.print_job._subtask_name = "06_Stjerner_til_krans"
        self.print_job.plate_idx = None
        # Aliases are what the real PrintJob reports for the same file on another storage.
        self.print_job._remote_file_aliases.side_effect = lambda candidates, selected: [
            selected
        ]
        self.cache = ModelCache(self.print_job)

    def _file(self, name):
        return RemoteMediaFile(
            name=name,
            path=f"/{name}",
            size=10,
            media_type="model",
            source="tcp6000",
            storage="udisk",
        )

    def test_logs_the_task_name_but_not_the_file_names(self):
        files = [self._file("other.gcode.3mf"), self._file("unrelated.3mf")]

        with self.assertLogs(LOGGER_NAME, level="DEBUG") as logs:
            selected = self.cache._select_model_files(
                files, ["06_Stjerner_til_krans.gcode.3mf"]
            )

        self.assertEqual(selected, [])
        message = next(
            r.getMessage()
            for r in logs.records
            if "No model candidate matched" in r.getMessage()
        )
        self.assertIn("06_Stjerner_til_krans", message)
        # The user's file names stay out of the log.
        self.assertNotIn("/other.gcode.3mf", message)
        self.assertNotIn("/unrelated.3mf", message)

    def test_logs_nothing_about_the_remote_files(self):
        files = [self._file(f"model_{i}.gcode.3mf") for i in range(45)]

        with self.assertLogs(LOGGER_NAME, level="DEBUG") as logs:
            self.cache._select_model_files(files, ["06_Stjerner_til_krans.gcode.3mf"])

        message = next(
            r.getMessage()
            for r in logs.records
            if "No model candidate matched" in r.getMessage()
        )
        self.assertNotIn("model_0", message)
        self.assertNotIn("more", message)

    def test_no_log_when_a_candidate_matches(self):
        files = [self._file("06_Stjerner_til_krans.gcode.3mf")]

        with self.assertLogs(LOGGER_NAME, level="DEBUG") as logs:
            selected = self.cache._select_model_files(
                files, ["06_Stjerner_til_krans.gcode.3mf"]
            )

        self.assertEqual(len(selected), 1)
        self.assertFalse(
            any("No model candidate matched" in r.getMessage() for r in logs.records)
        )


if __name__ == "__main__":
    unittest.main()
