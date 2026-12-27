"""Failures fetching models and timelapses from the printer must be visible at the default log level (#2062)."""

import logging
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

from pybambu.media_sources import RemoteMediaFile
from pybambu.models import PrintJob

LOGGER_NAME = "pybambu"


def _source(name, files=None, error=None):
    source = MagicMock()
    source.name = name
    if error is not None:
        source.list_files.side_effect = error
    else:
        source.list_files.return_value = files or []
    return source


def _remote_file(name="video_2025-09-25_10-00-00.mp4"):
    return RemoteMediaFile(
        name=name,
        path=f"/timelapse/{name}",
        size=4,
        media_type="timelapse",
        source="ftps",
        storage="sdcard",
    )


def _warnings(logs):
    return [r for r in logs.records if r.levelno >= logging.WARNING]


class TestCollectRemoteFilesWarnings(unittest.TestCase):
    def setUp(self):
        self.client = MagicMock()
        self.print_job = PrintJob(self.client)

    def test_warns_when_every_source_fails(self):
        sources = [
            _source(
                "ftps", error=ConnectionRefusedError("[Errno 111] Connection refused")
            ),
            _source("tcp6000", error=TimeoutError("timed out")),
        ]

        with self.assertLogs(LOGGER_NAME, level="DEBUG") as logs:
            files = self.print_job.model_cache._collect_remote_files(
                sources, media_type="timelapse", extensions=[".mp4"]
            )

        self.assertEqual(files, [])
        warnings = _warnings(logs)
        self.assertEqual(len(warnings), 1)
        message = warnings[0].getMessage()
        self.assertIn("timelapse", message)
        self.assertIn("Connection refused", message)
        self.assertIn("timed out", message)

    def test_warns_only_once_until_a_listing_succeeds(self):
        failing = [_source("ftps", error=OSError("No route to host"))]

        with self.assertLogs(LOGGER_NAME, level="DEBUG") as logs:
            self.print_job.model_cache._collect_remote_files(
                failing, media_type="model", extensions=[".3mf"]
            )
            self.print_job.model_cache._collect_remote_files(
                failing, media_type="timelapse", extensions=[".mp4"]
            )
        self.assertEqual(len(_warnings(logs)), 1)

        with self.assertLogs(LOGGER_NAME, level="DEBUG") as logs:
            self.print_job.model_cache._collect_remote_files(
                [_source("ftps")], media_type="model", extensions=[".3mf"]
            )
        self.assertTrue(
            any(
                r.levelno == logging.INFO and "reachable" in r.getMessage()
                for r in logs.records
            )
        )

        with self.assertLogs(LOGGER_NAME, level="DEBUG") as logs:
            self.print_job.model_cache._collect_remote_files(
                failing, media_type="model", extensions=[".3mf"]
            )
        self.assertEqual(len(_warnings(logs)), 1)

    def test_no_warning_when_one_source_works(self):
        sources = [
            _source("tcp6000", error=TimeoutError("timed out")),
            _source("ftps"),
        ]

        with self.assertLogs(LOGGER_NAME, level="DEBUG") as logs:
            self.print_job.model_cache._collect_remote_files(
                sources, media_type="model", extensions=[".3mf"]
            )

        self.assertEqual(_warnings(logs), [])

    def test_no_warning_without_sources(self):
        with self.assertNoLogs(LOGGER_NAME, level="WARNING"):
            self.print_job.model_cache._collect_remote_files(
                [], media_type="model", extensions=[".3mf"]
            )


class TestTimelapseDownloadWarning(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.client = MagicMock()
        self.client.cache_path = str(Path(self.tmp.name))
        self.client._test_mode = False
        self.client._timelapse_cache_count = -1
        self.print_job = PrintJob(self.client)

        self.print_job.model_cache._remote_media_sources = MagicMock(
            return_value=[_source("ftps")]
        )
        self.print_job.model_cache._close_remote_media_sources = MagicMock()
        self.print_job.model_cache._remote_file_is_stable = MagicMock(return_value=True)
        self.print_job.model_cache._remote_file_aliases = MagicMock(
            side_effect=lambda candidates, selected: [selected]
        )
        self.print_job.model_cache._collect_remote_files = MagicMock(
            return_value=[_remote_file()]
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_warns_when_timelapse_download_fails(self):
        self.print_job.model_cache._download_remote_file_atomic = MagicMock(
            side_effect=PermissionError("[Errno 13] Permission denied")
        )

        with self.assertLogs(LOGGER_NAME, level="DEBUG") as logs:
            self.print_job._async_download_timelapse()

        warnings = _warnings(logs)
        self.assertEqual(len(warnings), 1)
        self.assertIn("Permission denied", warnings[0].getMessage())
        self.assertIsNone(self.print_job.last_timelapse_path)

    def test_no_warning_when_timelapse_download_succeeds(self):
        def write(source, remote_file, local_path, progress_callback=None):
            local_path.parent.mkdir(parents=True, exist_ok=True)
            local_path.write_bytes(b"data")

        self.print_job.model_cache._download_remote_file_atomic = MagicMock(
            side_effect=write
        )

        with self.assertLogs(LOGGER_NAME, level="DEBUG") as logs:
            self.print_job._async_download_timelapse()

        self.assertEqual(_warnings(logs), [])


if __name__ == "__main__":
    unittest.main()
