"""Cache switches control automatic model and timelapse downloads."""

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
        self.assertTrue(_client().timelapse_download_enabled)

    def test_model_cache_can_be_disabled(self):
        client = _client(enable_model_cache=False)

        self.assertFalse(client.model_download_enabled)
        self.assertTrue(client.ftp_enabled)

    def test_timelapse_cache_can_be_disabled(self):
        client = _client(enable_timelapse_cache=False)

        self.assertFalse(client.timelapse_download_enabled)
        self.assertTrue(client.ftp_enabled)

    def test_legacy_zero_counts_disable_the_caches(self):
        client = _client(print_cache_count=0, timelapse_cache_count="0")

        self.assertFalse(client.model_download_enabled)
        self.assertFalse(client.timelapse_download_enabled)

    def test_new_switches_override_legacy_counts(self):
        client = _client(
            enable_model_cache=True,
            print_cache_count=0,
            enable_timelapse_cache=False,
            timelapse_cache_count=10,
        )

        self.assertTrue(client.model_download_enabled)
        self.assertFalse(client.timelapse_download_enabled)

    def test_never_on_without_a_host(self):
        client = _client(host="")
        self.assertFalse(client.ftp_enabled)
        self.assertFalse(client.model_download_enabled)


class PrintStartDownloadTest(unittest.TestCase):
    def setUp(self):
        self._cache = tempfile.TemporaryDirectory()
        self.addCleanup(self._cache.cleanup)

    def _job(self, model_download_enabled, timelapse_download_enabled=True):
        client = MagicMock()
        client.cache_path = self._cache.name
        client._test_mode = False
        client.ftp_enabled = True
        client.model_download_enabled = model_download_enabled
        client.timelapse_download_enabled = timelapse_download_enabled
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
        job.model_cache._remote_media_source = MagicMock(return_value=None)

        self.assertIsNone(job.model_cache.refresh_print_cache())

        job.model_cache._remote_media_source.assert_not_called()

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

    def test_print_finish_requests_timelapse_download(self):
        job = self._job(model_download_enabled=True)
        self._start_print(job)
        job._download_timelapse.reset_mock()

        job.print_update({"gcode_state": "FINISH"})

        job._download_timelapse.assert_called_once_with()

    def test_startup_requests_timelapse_download(self):
        job = self._job(model_download_enabled=True)

        job.print_update({"gcode_state": "IDLE"})

        job._download_timelapse.assert_called_once_with()

    def test_print_finish_does_not_request_timelapse_when_cache_is_disabled(self):
        job = self._job(model_download_enabled=True, timelapse_download_enabled=False)
        self._start_print(job)
        job._download_timelapse = PrintJob._download_timelapse.__get__(job, PrintJob)
        job.model_cache.download_timelapse_async = MagicMock()

        job.print_update({"gcode_state": "FINISH"})

        job.model_cache.download_timelapse_async.assert_not_called()


if __name__ == "__main__":
    unittest.main()
