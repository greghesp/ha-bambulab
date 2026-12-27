"""Issue #2443: a print cache count of 0 stops downloading each print's model.

Users who only want status entities (on eMMC-based hosts like the Home
Assistant Green) asked for a way to stop the integration writing the 3mf and
the G-code extracted from it to disk on every print. Setting "Number of models
to cache" to 0 skips the printer download; cloud task data is still used.
"""

import tempfile
import unittest
from unittest.mock import MagicMock

from pybambu.bambu_client import BambuClient
from pybambu.models import PrintJob


def _client(**config):
    return BambuClient(
        {
            "host": "192.0.2.10",
            "serial": "TESTSERIAL123",
            "enable_camera": False,
            **config,
        }
    )


class ModelDownloadFlagTest(unittest.TestCase):
    def test_on_by_default(self):
        self.assertTrue(_client().model_download_enabled)

    def test_on_for_any_nonzero_cache_count(self):
        for count in (-1, 1, 100):
            with self.subTest(count=count):
                self.assertTrue(_client(print_cache_count=count).model_download_enabled)

    def test_cache_count_zero_turns_it_off(self):
        client = _client(print_cache_count=0)
        self.assertFalse(client.model_download_enabled)
        self.assertEqual(0, client._print_cache_count)
        # Browsing the printer's files on request is unaffected.
        self.assertTrue(client.ftp_enabled)

    def test_cache_count_zero_from_the_options_string(self):
        self.assertFalse(_client(print_cache_count="0").model_download_enabled)

    def test_never_on_without_a_host(self):
        client = _client(host="")
        self.assertFalse(client.ftp_enabled)
        self.assertFalse(client.model_download_enabled)


class PrintStartDownloadTest(unittest.TestCase):
    def setUp(self):
        self._cache = tempfile.TemporaryDirectory()
        self.addCleanup(self._cache.cleanup)

    def _job(self, model_download_enabled):
        client = MagicMock()
        client.cache_path = self._cache.name
        client._test_mode = False
        client.ftp_enabled = True
        client.model_download_enabled = model_download_enabled
        client._device.supports_feature.return_value = False
        job = PrintJob(client)
        job._download_task_data_from_cloud = MagicMock()
        job.model_cache._find_cached_model = MagicMock(return_value=None)
        job.model_cache.refresh_print_cache_async = MagicMock()
        job.model_cache._apply_model_from_cache = MagicMock(return_value=False)
        job._download_timelapse = MagicMock()
        job._restore_active_print_record = MagicMock()
        return job

    def _start_print(self, job):
        job.print_update({"gcode_state": "IDLE"})
        job.print_update({"gcode_state": "PREPARE", "subtask_name": "Benchy"})
        job.print_update({"gcode_state": "RUNNING"})

    def test_model_is_downloaded_by_default(self):
        job = self._job(model_download_enabled=True)

        self._start_print(job)

        job.model_cache.refresh_print_cache_async.assert_called()

    def test_model_is_not_downloaded_when_turned_off(self):
        job = self._job(model_download_enabled=False)

        self._start_print(job)

        # The refresh is still requested, but refresh_print_cache() itself returns
        # without touching the printer when downloads are turned off.
        # Cloud task data (cover image, weight) is still fetched, and at print
        # start rather than waiting for a download that will never happen.
        job._download_task_data_from_cloud.assert_called()

    def test_refresh_print_cache_returns_without_downloading_when_turned_off(self):
        """The internal gate: with downloads off the refresh must not reach the
        printer, even when a task-name update requested it."""
        job = self._job(model_download_enabled=False)
        job.model_cache._remote_media_sources = MagicMock(return_value=[])

        self.assertFalse(job.model_cache.refresh_print_cache())

        job.model_cache._remote_media_sources.assert_not_called()

    def test_cloud_task_is_still_not_trusted_for_local_prints(self):
        """The newest cloud task can be an older job, so turning the download off
        must not make a local print show that job's cover or weight."""
        job = self._job(model_download_enabled=False)
        del job._download_task_data_from_cloud
        client = job._client
        client.bambu_cloud.auth_token = "token"
        client.bambu_cloud.get_latest_task_for_printer.return_value = {
            "id": 1,
            "weight": 4.44,
            "length": 145,
            "cover": "https://example.invalid/c.png",
            "status": 4,
            "amsDetailMapping": [],
        }
        job._print_type = "local"

        job._download_task_data_from_cloud()

        client.bambu_cloud.download.assert_not_called()
        self.assertEqual(0, job.print_weight)


if __name__ == "__main__":
    unittest.main()
