"""End time must not jump back to the start time while a print runs (issue #2388).

A running job's Bambu Cloud task (status 4) carries an endTime a few seconds after its startTime,
not the expected finish. While the model data is missing the cloud task is read again every
5 minutes, and that placeholder replaced the end time worked out from mc_remaining_time until the
next minute's remaining time arrived.
"""

import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

from pybambu.bambu_cloud import BambuCloud
from pybambu.models import PrintJob

SERIAL = "SERIAL"
TASK_ID = "1440266903"
STATUS_RUNNING = 4
REMAINING_MINUTES = 600

RUNNING_TASK = {
    "id": int(TASK_ID),
    "deviceId": SERIAL,
    "weight": 24.0,
    "length": 1000,
    "bedType": "textured_plate",
    "cover": "",
    "status": STATUS_RUNNING,
    "startTime": "2026-11-25T21:57:54Z",
    "endTime": "2026-11-25T21:58:16Z",
    "amsDetailMapping": [],
}


class EndTimeCloudRefreshTest(unittest.TestCase):
    def setUp(self):
        self.cloud = BambuCloud.__new__(BambuCloud)
        self.cloud._auth_token = "token"
        self.cloud.download = MagicMock(return_value=b"")
        self.cloud.get_tasklist = MagicMock(return_value={"hits": [RUNNING_TASK]})

        self.client = MagicMock()
        self.client._test_mode = False
        self.client._serial = SERIAL
        self.client.ftp_enabled = True
        self.client.bambu_cloud = self.cloud
        self.client._device.supports_feature.return_value = False
        self.client._device.external_spool[0].active = False
        self.client._device.external_spool[1].active = False
        self.client._device.info.usage_hours = 0

        self.job = PrintJob(self.client)
        self.job._download_timelapse = MagicMock()
        self.job._restore_active_print_record = MagicMock()
        self.job._update_active_print_record = MagicMock()
        # The printer's media download is what keeps failing in the report; it isn't under test.
        self.job.model_cache._find_cached_model = MagicMock(return_value=None)
        self.job.model_cache.refresh_print_cache_async = MagicMock()
        self.job.model_cache._apply_model_from_cache = MagicMock(return_value=False)

        self.job.print_update({"gcode_state": "IDLE"})
        self.job.print_update(
            {
                "gcode_state": "PREPARE",
                "print_type": "cloud",
                "subtask_name": "plate",
                "task_id": TASK_ID,
                "subtask_id": TASK_ID,
            }
        )
        # Reaching RUNNING without the model data reads the cloud task in the same update.
        self.job.print_update(
            {"gcode_state": "RUNNING", "mc_remaining_time": REMAINING_MINUTES}
        )
        self.expected_end = self.job.end_time

    def _media_retry(self):
        """What a failed model data read leaves behind, then the next update.

        A retry while the same job runs is the cloud task retry: the media retry
        window it used to share no longer exists."""
        self.job._loaded_model_data = False
        self.job._next_cloud_task_retry_at = None
        self.job._retry_cloud_task()
        self.job.print_update({"mc_percent": 5, "mc_remaining_time": REMAINING_MINUTES})

    def test_end_time_comes_from_the_remaining_time(self):
        expected = datetime.now(UTC) + timedelta(minutes=REMAINING_MINUTES)

        self.assertLess(abs(self.expected_end - expected), timedelta(minutes=2))

    def test_media_retry_keeps_the_end_time(self):
        calls = self.cloud.get_tasklist.call_count

        self._media_retry()

        self.assertGreater(self.cloud.get_tasklist.call_count, calls)
        self.assertEqual(self.expected_end, self.job.end_time)

    def test_media_retry_still_takes_the_cloud_start_time(self):
        self._media_retry()

        self.assertEqual(
            datetime(2026, 11, 25, 21, 57, 54, tzinfo=UTC), self.job.start_time
        )

    def test_cloud_outage_during_a_media_retry_keeps_the_times(self):
        started = self.job.start_time
        self.cloud.get_tasklist = MagicMock(return_value=None)

        self._media_retry()

        self.cloud.get_tasklist.assert_called()
        self.assertEqual(started, self.job.start_time)
        self.assertEqual(self.expected_end, self.job.end_time)

    def test_times_are_kept_when_idle_with_no_cloud_task(self):
        self.job.print_update({"gcode_state": "FINISH"})
        self.cloud.get_tasklist = MagicMock(return_value={"hits": []})

        self.job._download_task_data_from_cloud()

        self.assertIsNotNone(self.job.start_time)
        self.assertEqual(self.expected_end, self.job.end_time)


if __name__ == "__main__":
    unittest.main()
